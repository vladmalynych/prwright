"""ProcessRunner: env isolation, tee, line callback, timeout escalation (README 3.2, 3.7)."""

from __future__ import annotations

import os
import sys
import time
from datetime import timedelta
from pathlib import Path

import pytest

from prwright.errors import InfraError
from prwright.proc import LineCallback, ProcessResult, ProcessRunner

PY = sys.executable
ENV = {"PATH": os.environ.get("PATH", "/usr/bin:/bin")}


def run(
    tmp_path: Path,
    code: str,
    *,
    timeout: float = 10,
    grace: float = 1,
    env: dict[str, str] | None = None,
    on_line: LineCallback | None = None,
) -> ProcessResult:
    runner = ProcessRunner(kill_grace=timedelta(seconds=grace))
    return runner.run(
        [PY, "-c", code],
        env=ENV if env is None else env,
        cwd=tmp_path,
        timeout=timedelta(seconds=timeout),
        log_path=tmp_path / "logs" / "out.log",
        on_line=on_line,
    )


def test_tees_stdout_and_stderr_and_reports_exit_code(tmp_path: Path) -> None:
    result = run(
        tmp_path,
        "import sys; print('out'); sys.stdout.flush(); print('err', file=sys.stderr); sys.exit(3)",
    )
    assert result.exit_code == 3
    assert not result.timed_out
    assert not result.ok
    assert result.log_path.read_text().splitlines() == ["out", "err"]


def test_env_is_not_inherited(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GITHUB_TOKEN", "ghs_secret")
    result = run(tmp_path, "import os; print(sorted(os.environ))", env={**ENV, "ONLY_ME": "1"})
    listed = result.log_path.read_text()
    assert "ONLY_ME" in listed
    assert "GITHUB_TOKEN" not in listed


def test_runs_in_cwd(tmp_path: Path) -> None:
    result = run(tmp_path, "import os; print(os.getcwd())")
    assert Path(result.log_path.read_text().strip()).resolve() == tmp_path.resolve()


def test_line_callback_streams_lines(tmp_path: Path) -> None:
    seen: list[str] = []
    result = run(tmp_path, "print('{\"a\":1}'); print('two')", on_line=seen.append)
    assert result.ok
    assert seen == ['{"a":1}', "two"]


def test_timeout_sends_sigterm_to_group(tmp_path: Path) -> None:
    result = run(tmp_path, "import time; print('start', flush=True); time.sleep(30)", timeout=0.5)
    assert result.timed_out
    assert result.exit_code == -15
    assert result.duration_s < 5
    assert "start" in result.log_path.read_text()


def test_timeout_escalates_to_sigkill_after_grace(tmp_path: Path) -> None:
    code = (
        "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); "
        "print('ready', flush=True); time.sleep(30)"
    )
    result = run(tmp_path, code, timeout=0.5, grace=0.5)
    assert result.timed_out
    assert result.exit_code == -9
    assert result.duration_s < 5


def test_spawn_failure_is_infra_error(tmp_path: Path) -> None:
    with pytest.raises(InfraError):
        ProcessRunner().run(
            ["/nonexistent/prwright-binary"],
            env=ENV,
            cwd=tmp_path,
            timeout=timedelta(seconds=1),
            log_path=tmp_path / "x.log",
        )


def test_timeout_kills_the_whole_process_group(tmp_path: Path) -> None:
    code = (
        "import subprocess, sys, time\n"
        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])\n"
        "print(child.pid, flush=True)\n"
        "time.sleep(30)\n"
    )
    result = run(tmp_path, code, timeout=1)
    grandchild = int(result.log_path.read_text().split()[0])
    assert result.timed_out
    with pytest.raises(ProcessLookupError):
        for _ in range(50):
            os.kill(grandchild, 0)  # raises once the process is gone
            time.sleep(0.05)
