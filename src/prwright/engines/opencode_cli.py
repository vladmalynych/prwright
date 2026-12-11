"""`OpenCodeCliEngine`: drives `opencode run` headlessly (SPEC 3.7).

The engine owns four concerns, each in its own small unit:

* `TrustedControls` restores agent configuration from a default-branch snapshot and
  rejects symlinks before every call (R-ENG-1, "Before every agent call").
* `ProcessRunner` (shared with the check runner) spawns the CLI in its own process
  group and enforces the timeout with SIGTERM, `kill_grace`, then SIGKILL.
* `OpenCodeEventParser` (in `opencode_events`) turns stdout into a `ParsedRun`.
* `OpenCodeCliEngine` builds argv and env, and maps the outcome to a status (R-ENG-3).
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import tempfile
import time
from collections.abc import Iterable
from pathlib import Path

from prwright.config import EngineConfig, parse_duration
from prwright.engines.base import AgentRequest, AgentResult, AgentStatus
from prwright.engines.opencode_events import OpenCodeEventParser, ParsedRun
from prwright.errors import GateRejection, InfraError
from prwright.proc import ProcessRunner

log = logging.getLogger("prwright.engine")

FORBIDDEN_FLAGS = frozenset({"--auto", "--yolo", "--dangerously-skip-permissions"})
_XDG_DIRS = {
    "XDG_CONFIG_HOME": "config",
    "XDG_DATA_HOME": "data",
    "XDG_CACHE_HOME": "cache",
    "XDG_STATE_HOME": "state",
}
_SPAWN_FAILED_RC = -1


class TrustedControls:
    """Keeps agent configuration files equal to the default branch (SPEC 3.7, 8).

    `snapshot` is called once, before any PR head is checked out. `restore` is called
    before every agent call: it replaces each trusted path in the workdir with the
    snapshot copy (or deletes it when the default branch has none), then fails if the
    workdir contains a symlink, because OpenCode v2.4.3 checks lexical paths only.
    """

    def __init__(self, paths: Iterable[str], *, reject_symlinks: bool = True) -> None:
        self.paths = tuple(paths)
        self.reject_symlinks = reject_symlinks
        self._snapshot_dir: Path | None = None

    def snapshot(self, repo: Path, dest: Path) -> None:
        """Copy every trusted path that exists in `repo` into `dest`."""
        dest.mkdir(parents=True, exist_ok=True)
        for rel in self.paths:
            _copy_entry(repo / rel, dest / rel)
        self._snapshot_dir = dest

    def restore(self, repo: Path) -> None:
        """Reset trusted paths in `repo` from the snapshot, then check for symlinks."""
        if self._snapshot_dir is None:
            raise InfraError("trusted controls were never snapshotted; refusing to run")
        for rel in self.paths:
            target = repo / rel
            _remove_entry(target)
            _copy_entry(self._snapshot_dir / rel, target)
        if self.reject_symlinks:
            self._reject_symlinks(repo)

    @staticmethod
    def _reject_symlinks(repo: Path) -> None:
        for root, dirs, files in os.walk(repo):
            for name in (*dirs, *files):
                path = Path(root, name)
                if path.is_symlink():
                    raise GateRejection(
                        f"symlink in workdir: {path.relative_to(repo)} "
                        "(could bypass external_directory)"
                    )


def _remove_entry(path: Path) -> None:
    if path.is_symlink() or path.is_file():
        path.unlink()
    elif path.is_dir():
        shutil.rmtree(path)


def _copy_entry(src: Path, dest: Path) -> None:
    if src.is_symlink():
        raise GateRejection(f"trusted path is a symlink: {src}")
    if src.is_dir():
        shutil.copytree(src, dest, symlinks=True)
    elif src.is_file():
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dest)


class OpenCodeCliEngine:
    """`AgentEngine` backed by the `opencode` CLI (SPEC 3.7, R-ENG-1..4)."""

    name = "opencode-cli"

    def __init__(
        self,
        config: EngineConfig,
        llm_key_env: str,
        *,
        log_dir: Path | None = None,
        executable: str = "opencode",
    ) -> None:
        self.config = config
        self.llm_key_env = llm_key_env
        self.executable = executable
        self.log_dir = log_dir or Path(tempfile.mkdtemp(prefix="prwright-logs-"))
        self.controls = TrustedControls(
            config.trusted_paths, reject_symlinks=config.reject_symlinks
        )
        self._runner = ProcessRunner(kill_grace=parse_duration(config.kill_grace))

    # -- argv and env ---------------------------------------------------------------

    def build_argv(self, request: AgentRequest) -> list[str]:
        """The exact command line of R-ENG-1. Never adds a permission-bypass flag."""
        argv = [
            self.executable,
            "run",
            "--standalone",
            "--agent",
            request.agent_id,
            "--format",
            "json",
            "--archived",
            "--title",
            request.title,
        ]
        if request.model:
            argv += ["--model", request.model]
        if request.session:
            argv += ["--session", request.session]
        for attachment in request.attachments:
            argv += ["--file", str(attachment)]
        argv.append(request.prompt)
        return argv

    def build_env(self, request: AgentRequest, runtime_dir: Path) -> dict[str, str]:
        """Allowlisted host variables, configured extras and private XDG dirs."""
        names = {*self.config.env_allowlist, self.llm_key_env}
        env = {name: os.environ[name] for name in sorted(names) if name in os.environ}
        env.update(self.config.extra_env)
        env.update(request.env)
        for var, sub in _XDG_DIRS.items():
            path = runtime_dir / sub
            path.mkdir(parents=True, exist_ok=True)
            env[var] = str(path)
        return env

    # -- run ------------------------------------------------------------------------

    def run(self, request: AgentRequest) -> AgentResult:
        """Run one agent call and map the outcome per R-ENG-3."""
        self.controls.restore(request.workdir)
        argv = self.build_argv(request)
        if FORBIDDEN_FLAGS.intersection(argv[:-1]):
            raise GateRejection("refusing to run OpenCode with a permission-bypass flag")

        self.log_dir.mkdir(parents=True, exist_ok=True)
        fd, name = tempfile.mkstemp(
            prefix=f"{request.agent_id}-", suffix=".jsonl", dir=self.log_dir
        )
        os.close(fd)  # the runner tees the raw stream into this file
        raw_log_path = Path(name)
        parser = OpenCodeEventParser(workdir=str(request.workdir.resolve()))
        model = request.model or agent_model(request.workdir, request.agent_id)
        label = f"{request.title} · {short_model(model)}" if model else request.title
        log.info("start %s (agent %s, model %s)", label, request.agent_id, model or "unknown")
        started = time.monotonic()

        def on_line(line: str) -> None:
            live = parser.feed(line)
            if live is not None:
                log.info("[%s] %s", label, live)

        runtime_dir = Path(tempfile.mkdtemp(prefix="prwright-opencode-"))
        try:
            outcome = self._runner.run(
                argv,
                env=self.build_env(request, runtime_dir),
                cwd=request.workdir,
                timeout=request.timeout,
                log_path=raw_log_path,
                on_line=on_line,
            )
        except InfraError as exc:
            log.error("::error::cannot start OpenCode: %s", exc)
            return self._result(
                "infra_error", parser.summary(), raw_log_path, _SPAWN_FAILED_RC, error=str(exc)
            )
        finally:
            shutil.rmtree(runtime_dir, ignore_errors=True)

        parsed = parser.summary()
        status = map_status(outcome.exit_code, outcome.timed_out, parsed)
        log.info(
            "end %s: %s after %s, %d steps, %d tool calls",
            label,
            status,
            _duration(time.monotonic() - started),
            parsed.steps,
            parsed.tool_calls,
        )
        if status not in ("ok", "incomplete"):
            self._log_failure(outcome.exit_code, parsed)
        error = parsed.error or ("timed out" if outcome.timed_out else "")
        return self._result(status, parsed, raw_log_path, outcome.exit_code, error=error)

    def _result(
        self,
        status: AgentStatus,
        parsed: ParsedRun,
        raw_log_path: Path,
        exit_code: int,
        *,
        error: str = "",
    ) -> AgentResult:
        return AgentResult(
            status=status,
            final_text=parsed.final_text,
            raw_log_path=raw_log_path,
            session_id=parsed.session_id,
            exit_code=exit_code,
            steps=parsed.steps,
            tool_calls=parsed.tool_calls,
            tokens_out=parsed.tokens_out,
            tokens_out_max=parsed.tokens_out_max,
            peak_context=parsed.peak_context,
            subagent_calls=parsed.subagent_calls,
            engine_version=self.config.version,
            error=error,
        )

    @staticmethod
    def _log_failure(exit_code: int, parsed: ParsedRun) -> None:
        """The #31 fix: always surface the rc and the last 20 event lines."""
        log.error("::error::OpenCode exited with rc %d", exit_code)
        for line in parsed.tail:
            log.error("%s", line)


_FRONTMATTER_MODEL = re.compile(r"^model:\s*[\"']?([^\s\"'#]+)", re.MULTILINE)


def agent_model(workdir: Path, agent_id: str) -> str | None:
    """The model an OpenCode agent runs on when prwright.yml sets none, for log lines.

    Looks at the agent file's frontmatter, then at `agent.<id>.model` in opencode.json.
    Best effort: returns None when neither names one.
    """
    for rel in (f".opencode/agents/{agent_id}.md", f".opencode/agent/{agent_id}.md"):
        path = workdir / rel
        if path.is_file():
            text = path.read_text(encoding="utf-8", errors="replace")
            front = text.split("---", 2)[1] if text.startswith("---") else ""
            if match := _FRONTMATTER_MODEL.search(front):
                return match.group(1)
    for rel in ("opencode.json", ".opencode/opencode.json"):
        path = workdir / rel
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        agents = data.get("agent") if isinstance(data, dict) else None
        agent = agents.get(agent_id) if isinstance(agents, dict) else None
        model = agent.get("model") if isinstance(agent, dict) else None
        if isinstance(model, str) and model:
            return model
    return None


def short_model(model: str) -> str:
    """`litellm/chatgpt-6.2-sol#high` -> `chatgpt-6.2-sol`."""
    return model.rsplit("/", 1)[-1].split("#", 1)[0]


def _duration(seconds: float) -> str:
    minutes, secs = divmod(round(seconds), 60)
    return f"{minutes}m{secs:02d}s" if minutes else f"{secs}s"


def map_status(exit_code: int, timed_out: bool, parsed: ParsedRun) -> AgentStatus:
    """R-ENG-3 status table."""
    if timed_out:
        return "timeout"
    if exit_code == 1 or parsed.error is not None:
        return "failed"
    if exit_code != 0:
        return "infra_error"
    if parsed.final_reason != "stop" or not parsed.final_text.strip():
        return "incomplete"
    return "ok"
