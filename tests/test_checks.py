"""CheckRunner: order, env filtering (R25), feedback tail, rerun on tree change (README 6.4)."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from prwright.checks import CheckEnvironment, CheckRunner
from prwright.config import ChecksConfig, CommandSpec

PY = sys.executable


def cmd(code: str, **kw: object) -> CommandSpec:
    return CommandSpec.model_validate({"run": [PY, "-c", code], **kw})


def make_runner(tmp_path: Path, config: ChecksConfig, source: dict[str, str]) -> CheckRunner:
    environment = CheckEnvironment(config.pass_env, source=source)
    return CheckRunner(config, tmp_path, tmp_path / "logs", environment=environment)


def git_repo(path: Path) -> None:
    for args in (
        ["init", "-q"],
        ["add", "-A"],
        ["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init", "--allow-empty"],
    ):
        subprocess.run(["git", *args], cwd=path, check=True)


SOURCE = {
    "PATH": "/usr/bin:/bin",
    "HOME": "/home/runner",
    "PLAYWRIGHT_BROWSERS_PATH": "/ms-playwright",
    "GITHUB_TOKEN": "ghs_x",
    "GH_TOKEN": "ghp_x",
    "AIB_APP_KEY": "k",
    "ACTIONS_RUNTIME_TOKEN": "t",
    "LITELLM_API_KEY": "sk-1",
    "UNLISTED": "nope",
}


def test_r25_pass_env_passes_playwright_and_never_tokens() -> None:
    config = ChecksConfig(
        pass_env=(
            "PLAYWRIGHT_BROWSERS_PATH",
            "GITHUB_TOKEN",
            "GH_TOKEN",
            "AIB_APP_KEY",
            "ACTIONS_RUNTIME_TOKEN",
            "LITELLM_API_KEY",
        )
    )
    env = CheckEnvironment(config.pass_env, source=SOURCE).for_command(
        cmd("pass", env={"SKIP": "graphify-update", "MY_TOKEN": "x"})
    )
    assert env == {
        "PATH": "/usr/bin:/bin",
        "HOME": "/home/runner",
        "PLAYWRIGHT_BROWSERS_PATH": "/ms-playwright",
        "SKIP": "graphify-update",
    }


def test_custom_llm_key_name_is_filtered() -> None:
    environment = CheckEnvironment(
        ("MODEL_KEY",), source={"MODEL_KEY": "sk"}, llm_key_env="MODEL_KEY"
    )
    assert environment.for_command(cmd("pass")) == {}


def test_child_process_sees_filtered_env(tmp_path: Path) -> None:
    config = ChecksConfig(
        commands=(cmd("import os, sys; print(sorted(os.environ)); sys.exit(1)", name="env"),),
        pass_env=("PLAYWRIGHT_BROWSERS_PATH", "GITHUB_TOKEN"),
    )
    report = make_runner(tmp_path, config, SOURCE).run()
    listed = report.results[0].log_path.read_text()
    assert "PLAYWRIGHT_BROWSERS_PATH" in listed
    assert "GITHUB_TOKEN" not in listed
    assert "UNLISTED" not in listed


def test_all_pass(tmp_path: Path) -> None:
    config = ChecksConfig(commands=(cmd("print('a')", name="a"), cmd("print('b')", name="b")))
    report = make_runner(tmp_path, config, SOURCE).run()
    assert report.passed
    assert [r.name for r in report.results] == ["a", "b"]
    assert report.feedback == ""


def test_failure_feedback_is_tail_of_each_failing_log(tmp_path: Path) -> None:
    failing = "import sys\nfor i in range(10): print(f'line {i}')\nsys.exit(2)"
    config = ChecksConfig(
        commands=(cmd(failing, name="one"), cmd("pass", name="ok"), cmd("raise SystemExit(5)")),
        feedback_tail_lines=3,
    )
    report = make_runner(tmp_path, config, SOURCE).run()
    assert not report.passed
    assert [r.passed for r in report.results] == [False, True, False]
    expected_first = f"\n{report.results[0].command} (exit 2)\nline 7\nline 8\nline 9\n"
    assert report.feedback.startswith(expected_first)
    assert f"{report.results[2].command} (exit 5)\n" in report.feedback


def test_timeout_is_reported_in_feedback(tmp_path: Path) -> None:
    config = ChecksConfig(commands=(cmd("import time; time.sleep(5)", timeout="1s"),))
    report = make_runner(tmp_path, config, SOURCE).run()
    assert not report.passed
    assert report.timed_out
    assert "(timed out)" in report.feedback


FIXER = (
    "import pathlib, sys\n"
    "p = pathlib.Path('f.txt')\n"
    "if p.read_text() != 'fixed\\n':\n"
    "    p.write_text('fixed\\n'); sys.exit(1)\n"
)


def test_rerun_once_when_tree_changed(tmp_path: Path) -> None:
    (tmp_path / "f.txt").write_text("dirty\n")
    git_repo(tmp_path)
    config = ChecksConfig(commands=(cmd(FIXER, name="pre-commit", rerun_if_tree_changed=True),))
    report = make_runner(tmp_path, config, SOURCE).run()
    assert report.passed
    assert report.results[0].reran
    assert report.results[0].log_path.name.endswith("-rerun.log")


def test_no_rerun_without_flag(tmp_path: Path) -> None:
    (tmp_path / "f.txt").write_text("dirty\n")
    git_repo(tmp_path)
    config = ChecksConfig(commands=(cmd(FIXER, name="pre-commit"),))
    report = make_runner(tmp_path, config, SOURCE).run()
    assert not report.passed
    assert not report.results[0].reran


def test_no_rerun_when_tree_unchanged(tmp_path: Path) -> None:
    git_repo(tmp_path)
    config = ChecksConfig(commands=(cmd("raise SystemExit(1)", rerun_if_tree_changed=True),))
    report = make_runner(tmp_path, config, SOURCE).run()
    assert not report.passed
    assert not report.results[0].reran


def test_setup_stops_at_first_failure(tmp_path: Path) -> None:
    runner = make_runner(tmp_path, ChecksConfig(), SOURCE)
    report = runner.run_setup((cmd("pass"), cmd("raise SystemExit(4)"), cmd("pass")))
    assert not report.passed
    assert len(report.results) == 2
    assert "(exit 4)" in report.feedback


@pytest.mark.parametrize("name", ["GITHUB_TOKEN", "AIB_X", "LITELLM_API_KEY", "npm_token"])
def test_is_secret(name: str) -> None:
    assert CheckEnvironment(()).is_secret(name)
