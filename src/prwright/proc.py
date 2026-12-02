"""Process runner (README 3.2 "Process runner", 3.7 timeout behaviour).

Every external program the bot starts (OpenCode, check commands, setup commands)
goes through `ProcessRunner`. It enforces four rules:

* the child gets exactly the environment it is given, nothing inherited;
* the child leads its own process group, so a timeout reaches its descendants;
* on timeout the group gets SIGTERM, then `kill_grace` to exit, then SIGKILL
  (today's `timeout -k 30s`);
* combined stdout and stderr are teed to a log file, line by line, with an
  optional per-line callback (the OpenCode engine streams NDJSON through it).
"""

from __future__ import annotations

import contextlib
import os
import signal
import subprocess
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from typing import IO

from prwright.errors import InfraError

LineCallback = Callable[[str], None]

_READER_JOIN_TIMEOUT_S = 5.0


@dataclass(frozen=True)
class ProcessResult:
    """Outcome of one process run.

    `exit_code` is the raw return code; a negative value means the process was
    ended by that signal number (for example -15 after a timeout SIGTERM).
    """

    exit_code: int
    timed_out: bool
    duration_s: float
    log_path: Path

    @property
    def ok(self) -> bool:
        return self.exit_code == 0 and not self.timed_out


class _OutputTee:
    """Copies a child's output stream to a log file and an optional callback."""

    def __init__(self, stream: IO[bytes], log: IO[bytes], on_line: LineCallback | None) -> None:
        self._stream = stream
        self._log = log
        self._on_line = on_line
        self._thread = threading.Thread(target=self._pump, name="proc-tee", daemon=True)
        self.callback_error: BaseException | None = None

    def start(self) -> None:
        self._thread.start()

    def join(self, timeout: float) -> None:
        self._thread.join(timeout)

    def _pump(self) -> None:
        for raw in iter(self._stream.readline, b""):
            self._log.write(raw)
            self._log.flush()
            if self._on_line is not None and self.callback_error is None:
                try:
                    self._on_line(raw.decode("utf-8", errors="replace").rstrip("\r\n"))
                except Exception as exc:  # a bad callback must not stall the child
                    self.callback_error = exc


class ProcessRunner:
    """Runs one argv with an explicit env, its own process group and a hard timeout."""

    def __init__(self, kill_grace: timedelta = timedelta(seconds=30)) -> None:
        self.kill_grace = kill_grace

    def run(
        self,
        argv: Sequence[str],
        *,
        env: Mapping[str, str],
        cwd: Path,
        timeout: timedelta,
        log_path: Path,
        on_line: LineCallback | None = None,
    ) -> ProcessResult:
        """Run `argv` to completion or until `timeout`, teeing output to `log_path`.

        Raises `InfraError` when the program cannot be started at all; the
        engine maps that to `infra_error` (README 3.7, R-ENG-3).
        """
        log_path.parent.mkdir(parents=True, exist_ok=True)
        started = time.monotonic()
        with log_path.open("wb") as log:
            try:
                child = subprocess.Popen(
                    list(argv),
                    env=dict(env),
                    cwd=cwd,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    start_new_session=True,
                )
            except OSError as exc:
                raise InfraError(f"cannot start {argv[0]!r}: {exc}") from exc
            assert child.stdout is not None
            tee = _OutputTee(child.stdout, log, on_line)
            tee.start()
            timed_out = self._wait(child, timeout)
            # Leftover descendants could keep the pipe open; the group dies with its leader.
            self._signal_group(child.pid, signal.SIGKILL)
            tee.join(_READER_JOIN_TIMEOUT_S)
            child.stdout.close()
        if tee.callback_error is not None:
            raise tee.callback_error
        return ProcessResult(
            exit_code=child.returncode,
            timed_out=timed_out,
            duration_s=time.monotonic() - started,
            log_path=log_path,
        )

    def _wait(self, child: subprocess.Popen[bytes], timeout: timedelta) -> bool:
        """Wait for the child; on timeout escalate SIGTERM -> grace -> SIGKILL.

        Returns True when the timeout fired.
        """
        try:
            child.wait(timeout=timeout.total_seconds())
            return False
        except subprocess.TimeoutExpired:
            pass
        self._signal_group(child.pid, signal.SIGTERM)
        try:
            child.wait(timeout=self.kill_grace.total_seconds())
        except subprocess.TimeoutExpired:
            self._signal_group(child.pid, signal.SIGKILL)
            child.wait()
        return True

    @staticmethod
    def _signal_group(pgid: int, sig: signal.Signals) -> None:
        with contextlib.suppress(ProcessLookupError, PermissionError):  # group already gone
            os.killpg(pgid, sig)
