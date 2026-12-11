"""OpenCode engine tests: the NDJSON parser on golden fixtures (R-ENG-2) and the
CLI engine end to end against a fake `opencode` script on PATH (R-ENG-1, R-ENG-3)."""

from __future__ import annotations

import logging
import os
import stat
from datetime import timedelta
from pathlib import Path

import pytest

from prwright.config import Config, EngineConfig
from prwright.engines import build_engine
from prwright.engines.base import AgentRequest
from prwright.engines.opencode_cli import (
    FORBIDDEN_FLAGS,
    OpenCodeCliEngine,
    TrustedControls,
    agent_model,
    short_model,
)
from prwright.engines.opencode_events import OpenCodeEventParser, ParsedRun, describe_error
from prwright.errors import ConfigError, GateRejection, InfraError

FIXTURES = Path(__file__).parent / "fixtures" / "opencode" / "2.4.3"


def parse_fixture(name: str) -> tuple[ParsedRun, list[str]]:
    parser = OpenCodeEventParser()
    live = []
    for line in (FIXTURES / name).read_text(encoding="utf-8").splitlines():
        out = parser.feed(line)
        if out is not None:
            live.append(out)
    return parser.summary(), live


# -- parser -------------------------------------------------------------------------


def test_parser_success() -> None:
    run, live = parse_fixture("success.jsonl")
    assert run.session_id == "ses_root01"
    assert run.error is None
    assert run.final_reason == "stop"
    assert run.final_text == "## Implementation brief\n### Goal\nLoad config once."
    assert run.steps == 2  # the child-session step_finish is not counted
    assert run.tool_calls == 2
    assert run.subagent_calls == 1
    assert run.tokens_out == 60 + 150
    assert run.tokens_out_max == 150
    assert run.peak_context == 2000
    assert live == ["read src/app/main.py", "subagent explore"]
    assert len(run.tail) == 9


def test_parser_tool_error_marks_log_line() -> None:
    run, live = parse_fixture("tool_error.jsonl")
    assert live == ["bash pytest -q tests/test_loader.py (error)"]
    assert run.error is None
    assert run.final_reason == "stop"
    assert run.final_text.startswith("Tests fail before")


def test_parser_step_limit_has_no_final_text() -> None:
    run, live = parse_fixture("step_limit.jsonl")
    assert run.final_reason == "tool-calls"
    assert run.final_text == ""  # earlier message text does not leak into the final
    assert run.steps == 2
    assert live == ["grep def load_config", "edit src/app/config.py"]


def test_parser_api_error_v243_shape() -> None:
    run, _ = parse_fixture("api_error.jsonl")
    assert run.error == "APIError: litellm: 503 Service Unavailable"
    assert run.final_reason is None
    assert run.steps == 0


def test_parser_tolerates_garbage() -> None:
    run, live = parse_fixture("garbage_lines.jsonl")
    assert run.session_id == "ses_root05"
    assert run.final_text == "Done."
    assert run.final_reason == "stop"
    assert run.tokens_out == 12
    assert run.peak_context == 0
    assert live == ["glob"]


def test_describe_error_accepts_both_shapes() -> None:
    assert describe_error({"type": "APIError", "message": "boom"}) == "APIError: boom"
    assert (
        describe_error({"name": "ProviderAuthError", "data": {"message": "bad key"}})
        == "ProviderAuthError: bad key"
    )
    assert describe_error("nonsense") == "unknown error"


def test_parser_cuts_long_log_lines_and_keeps_twenty_tail_lines() -> None:
    parser = OpenCodeEventParser()
    long_cmd = "x" * 300
    line = parser.feed(
        '{"type":"tool_use","sessionID":"s","part":{"tool":"bash",'
        f'"state":{{"status":"error","input":{{"command":"{long_cmd}"}}}}}}}}'
    )
    assert line is not None
    assert line.endswith(" (error)")
    assert len(line) == 120 + len(" (error)")
    for i in range(30):
        parser.feed(f"noise {i}")
    assert len(parser.summary().tail) == 20
    assert parser.summary().tail[-1] == "noise 29"


def test_parser_shows_workdir_paths_relative() -> None:
    parser = OpenCodeEventParser(workdir="/w/repo/")
    edit = parser.feed(
        '{"type":"tool_use","part":{"tool":"edit",'
        '"state":{"input":{"filePath":"/w/repo/tests/test_api.py"}}}}'
    )
    shell = parser.feed(
        '{"type":"tool_use","part":{"tool":"bash",'
        '"state":{"input":{"command":"cd /w/repo && pytest -q /w/repo/tests"}}}}'
    )
    assert edit == "edit tests/test_api.py"
    assert shell == "bash pytest -q tests"


def test_agent_model_from_frontmatter_then_opencode_json(tmp_path: Path) -> None:
    assert agent_model(tmp_path, "developer") is None
    (tmp_path / "opencode.json").write_text(
        '{"agent": {"developer": {"model": "litellm/local-llamacpp-qwen3.8-27b"}}}',
        encoding="utf-8",
    )
    assert agent_model(tmp_path, "developer") == "litellm/local-llamacpp-qwen3.8-27b"
    agents = tmp_path / ".opencode" / "agents"
    agents.mkdir(parents=True)
    (agents / "developer.md").write_text(
        "---\ndescription: dev\nmodel: litellm/chatgpt-6.2-sol\n---\nmodel: not this\n",
        encoding="utf-8",
    )
    assert agent_model(tmp_path, "developer") == "litellm/chatgpt-6.2-sol"
    (tmp_path / "opencode.json").write_text('{"agent": []}', encoding="utf-8")
    assert agent_model(tmp_path, "reviewer") is None


def test_short_model() -> None:
    assert short_model("litellm/chatgpt-6.2-sol#high") == "chatgpt-6.2-sol"
    assert short_model("qwen") == "qwen"


# -- engine end to end --------------------------------------------------------------


@pytest.fixture
def bin_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "bin"
    path.mkdir()
    monkeypatch.setenv("PATH", f"{path}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("LITELLM_API_KEY", "sk-test")
    monkeypatch.setenv("PRWRIGHT_SECRET_NOT_ALLOWED", "leak")
    return path


def install_opencode(bin_dir: Path, body: str) -> Path:
    """Write a fake `opencode` that records argv and env, then runs `body`."""
    record = bin_dir.parent / "record"
    record.mkdir(exist_ok=True)
    script = bin_dir / "opencode"
    script.write_text(
        f"#!/bin/sh\nprintf '%s\\n' \"$@\" > '{record}/argv'\nenv > '{record}/env'\n{body}\n",
        encoding="utf-8",
    )
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    return record


def echo_fixture(name: str, rc: int = 0) -> str:
    return f"cat '{FIXTURES / name}'\nexit {rc}"


@pytest.fixture
def workdir(tmp_path: Path) -> Path:
    path = tmp_path / "repo"
    (path / ".opencode").mkdir(parents=True)
    (path / ".opencode" / "agent.md").write_text("trusted", encoding="utf-8")
    (path / "src").mkdir()
    return path


def make_engine(tmp_path: Path, workdir: Path, **overrides: object) -> OpenCodeCliEngine:
    config = EngineConfig.model_validate({"kill_grace": "1s", **overrides})
    engine = OpenCodeCliEngine(config, "LITELLM_API_KEY", log_dir=tmp_path / "logs")
    engine.controls.snapshot(workdir, tmp_path / "snapshot")
    return engine


def request(workdir: Path, **kwargs: object) -> AgentRequest:
    fields: dict[str, object] = {
        "agent_id": "developer",
        "prompt": "Implement the attached issue brief.",
        "workdir": workdir,
        "timeout": timedelta(seconds=10),
        "title": "aib implement #7 r1",
    }
    fields.update(kwargs)
    return AgentRequest(**fields)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("fixture", "rc", "status"),
    [
        ("success.jsonl", 0, "ok"),
        ("tool_error.jsonl", 0, "ok"),
        ("step_limit.jsonl", 0, "incomplete"),
        ("api_error.jsonl", 1, "failed"),
        ("api_error.jsonl", 0, "failed"),
        ("garbage_lines.jsonl", 0, "ok"),
        ("success.jsonl", 3, "infra_error"),
    ],
)
def test_engine_status_mapping(
    tmp_path: Path, bin_dir: Path, workdir: Path, fixture: str, rc: int, status: str
) -> None:
    install_opencode(bin_dir, echo_fixture(fixture, rc))
    result = make_engine(tmp_path, workdir).run(request(workdir))
    assert result.status == status
    assert result.exit_code == rc
    assert result.engine_version == "2.4.3"
    assert result.raw_log_path is not None
    assert result.raw_log_path.read_text(encoding="utf-8") == (FIXTURES / fixture).read_text(
        encoding="utf-8"
    )


def test_engine_success_result_fields(tmp_path: Path, bin_dir: Path, workdir: Path) -> None:
    install_opencode(bin_dir, echo_fixture("success.jsonl"))
    result = make_engine(tmp_path, workdir).run(request(workdir))
    assert result.ok
    assert result.session_id == "ses_root01"
    assert result.final_text.endswith("Load config once.")
    assert (result.steps, result.tool_calls, result.subagent_calls) == (2, 2, 1)
    assert (result.tokens_out, result.tokens_out_max, result.peak_context) == (210, 150, 2000)


def test_engine_argv_and_env(tmp_path: Path, bin_dir: Path, workdir: Path) -> None:
    record = install_opencode(bin_dir, echo_fixture("success.jsonl"))
    attachment = tmp_path / "context.md"
    attachment.write_text("ctx", encoding="utf-8")
    req = request(
        workdir, model="litellm/chatgpt-6.2-sol", session="ses_prev", attachments=(attachment,)
    )
    make_engine(tmp_path, workdir).run(req)

    argv = (record / "argv").read_text(encoding="utf-8").splitlines()
    assert argv == [
        "run",
        "--standalone",
        "--agent",
        "developer",
        "--format",
        "json",
        "--archived",
        "--title",
        "aib implement #7 r1",
        "--model",
        "litellm/chatgpt-6.2-sol",
        "--session",
        "ses_prev",
        "--file",
        str(attachment),
        "Implement the attached issue brief.",
    ]
    assert not FORBIDDEN_FLAGS.intersection(argv)

    env = dict(
        line.split("=", 1)
        for line in (record / "env").read_text(encoding="utf-8").splitlines()
        if "=" in line
    )
    assert env["LITELLM_API_KEY"] == "sk-test"
    assert env["OPENCODE_DISABLE_CLAUDE_CODE_PROMPT"] == "1"
    assert "PRWRIGHT_SECRET_NOT_ALLOWED" not in env
    for var in ("XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME", "XDG_STATE_HOME"):
        assert env[var].startswith(str(Path(env["XDG_CONFIG_HOME"]).parent))
    assert not Path(env["XDG_CONFIG_HOME"]).exists()  # runtime dir removed after the run


def test_engine_timeout_escalates_to_sigkill(tmp_path: Path, bin_dir: Path, workdir: Path) -> None:
    install_opencode(bin_dir, "trap '' TERM\nsleep 30")
    result = make_engine(tmp_path, workdir).run(request(workdir, timeout=timedelta(seconds=0.5)))
    assert result.status == "timeout"


def test_engine_labels_every_log_line(
    tmp_path: Path, bin_dir: Path, workdir: Path, caplog: pytest.LogCaptureFixture
) -> None:
    install_opencode(bin_dir, echo_fixture("success.jsonl"))
    with caplog.at_level(logging.INFO, logger="prwright.engine"):
        make_engine(tmp_path, workdir).run(
            request(workdir, title="review #7 round 2", model="litellm/chatgpt-6.2-sol")
        )
    messages = [r.getMessage() for r in caplog.records]
    label = "review #7 round 2 · chatgpt-6.2-sol"
    assert messages[0] == f"start {label} (agent developer, model litellm/chatgpt-6.2-sol)"
    assert f"[{label}] read src/app/main.py" in messages
    assert messages[-1].startswith(f"end {label}: ok after ")
    assert messages[-1].endswith(", 2 steps, 2 tool calls")


def test_engine_logs_failure_tail(
    tmp_path: Path, bin_dir: Path, workdir: Path, caplog: pytest.LogCaptureFixture
) -> None:
    install_opencode(bin_dir, echo_fixture("api_error.jsonl", 1))
    with caplog.at_level(logging.ERROR, logger="prwright.engine"):
        make_engine(tmp_path, workdir).run(request(workdir))
    messages = [r.getMessage() for r in caplog.records]
    assert "::error::OpenCode exited with rc 1" in messages
    assert any("APIError" in m for m in messages)


def test_engine_spawn_failure_is_infra_error(tmp_path: Path, workdir: Path) -> None:
    config = EngineConfig()
    engine = OpenCodeCliEngine(
        config,
        "LITELLM_API_KEY",
        log_dir=tmp_path / "logs",
        executable=str(tmp_path / "missing-opencode"),
    )
    engine.controls.snapshot(workdir, tmp_path / "snapshot")
    result = engine.run(request(workdir))
    assert result.status == "infra_error"
    assert result.error


# -- trusted controls ---------------------------------------------------------------


def test_restore_resets_trusted_paths(tmp_path: Path, bin_dir: Path, workdir: Path) -> None:
    install_opencode(bin_dir, echo_fixture("success.jsonl"))
    engine = make_engine(tmp_path, workdir)
    (workdir / ".opencode" / "agent.md").write_text("tampered", encoding="utf-8")
    (workdir / ".opencode" / "extra.md").write_text("planted", encoding="utf-8")
    (workdir / "AGENTS.md").write_text("planted", encoding="utf-8")
    engine.run(request(workdir))
    assert (workdir / ".opencode" / "agent.md").read_text(encoding="utf-8") == "trusted"
    assert not (workdir / ".opencode" / "extra.md").exists()
    assert not (workdir / "AGENTS.md").exists()


def test_restore_rejects_symlinks(tmp_path: Path, workdir: Path) -> None:
    controls = TrustedControls([".opencode"])
    controls.snapshot(workdir, tmp_path / "snapshot")
    (workdir / "src" / "escape").symlink_to("/etc")
    with pytest.raises(GateRejection, match="escape"):
        controls.restore(workdir)


def test_restore_allows_symlinks_when_disabled(tmp_path: Path, workdir: Path) -> None:
    controls = TrustedControls([".opencode"], reject_symlinks=False)
    controls.snapshot(workdir, tmp_path / "snapshot")
    (workdir / "src" / "escape").symlink_to("/etc")
    controls.restore(workdir)


def test_restore_without_snapshot_fails_closed(workdir: Path) -> None:
    with pytest.raises(InfraError):
        TrustedControls([".opencode"]).restore(workdir)


# -- factory ------------------------------------------------------------------------


def _config(kind: str) -> Config:
    return Config.model_validate(
        {"schema_version": 1, "repository": {"owner": "acme"}, "engine": {"kind": kind}}
    )


def test_build_engine_opencode() -> None:
    engine = build_engine(_config("opencode-cli"))
    assert isinstance(engine, OpenCodeCliEngine)
    assert engine.name == "opencode-cli"


def test_build_engine_rejects_fake() -> None:
    with pytest.raises(ConfigError):
        build_engine(_config("fake"))
