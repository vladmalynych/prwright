"""Check runner (README 6.4 "checks", 5.13 `checks` and `setup`).

Checks run outside the agent, in order, with a minimal environment: PATH and
HOME, the names in `checks.pass_env`, and the command's own `env`. Secrets are
filtered out even when the config lists them (R25): the GitHub token, `AIB_*`
variables, anything that looks like a token, and the LiteLLM key.
"""

from __future__ import annotations

import os
import re
import shlex
import shutil
import subprocess
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from prwright.config import ChecksConfig, CommandSpec, parse_duration
from prwright.proc import ProcessResult, ProcessRunner

_BASE_ENV = ("PATH", "HOME")
_SECRET_NAME = re.compile(
    r"^(AIB_.*|LITELLM_.*|.*TOKEN.*|.*SECRET.*|.*PASSWORD.*|.*API_KEY.*|.*PRIVATE_KEY.*)$",
    re.IGNORECASE,
)


class CheckEnvironment:
    """Builds the environment for check and setup commands, never leaking secrets (R25)."""

    def __init__(
        self,
        pass_env: Sequence[str],
        *,
        source: Mapping[str, str] | None = None,
        llm_key_env: str = "LITELLM_API_KEY",
    ) -> None:
        self._pass_env = tuple(pass_env)
        self._source = os.environ if source is None else source
        self._llm_key_env = llm_key_env

    def is_secret(self, name: str) -> bool:
        return name == self._llm_key_env or _SECRET_NAME.match(name) is not None

    def for_command(self, spec: CommandSpec) -> dict[str, str]:
        env: dict[str, str] = {}
        for name in (*_BASE_ENV, *self._pass_env):
            if name in self._source:
                env[name] = self._source[name]
        env.update(spec.env)
        return {name: value for name, value in env.items() if not self.is_secret(name)}


@dataclass(frozen=True)
class CheckResult:
    """One command run (the last attempt, if it was re-run)."""

    name: str
    command: str
    exit_code: int
    timed_out: bool
    duration_s: float
    log_path: Path
    reran: bool = False

    @property
    def passed(self) -> bool:
        return self.exit_code == 0 and not self.timed_out


@dataclass(frozen=True)
class CheckReport:
    """All check results plus the feedback text the developer gets on failure."""

    passed: bool
    results: list[CheckResult]
    feedback: str

    @property
    def timed_out(self) -> bool:
        return any(result.timed_out for result in self.results)


class TreeFingerprint:
    """Hashes the working tree (tracked and untracked files) without touching the index.

    `exclude` (the logs directory, when it lives inside the tree) is left out, so
    a check's own log does not count as a tree change.
    """

    def __init__(self, workdir: Path, exclude: Path | None = None) -> None:
        self._workdir = workdir
        self._pathspec = ["--", "."]
        if exclude is not None and exclude.resolve().is_relative_to(workdir.resolve()):
            relative = exclude.resolve().relative_to(workdir.resolve()).as_posix()
            if relative != ".":
                self._pathspec.append(f":(exclude){relative}")

    def take(self) -> str | None:
        """Return the tree id of the working tree, or None outside a git repo."""
        index = self._git("rev-parse", "--path-format=absolute", "--git-path", "index")
        if index is None:
            return None
        with tempfile.TemporaryDirectory(prefix="prwright-index-") as tmp:
            temp_index = Path(tmp) / "index"
            if Path(index).exists():
                shutil.copyfile(index, temp_index)  # reuse the stat cache
            env = {**os.environ, "GIT_INDEX_FILE": str(temp_index)}
            if self._git("add", "-A", *self._pathspec, env=env) is None:
                return None
            return self._git("write-tree", env=env)

    def _git(self, *args: str, env: Mapping[str, str] | None = None) -> str | None:
        done = subprocess.run(
            ["git", *args],
            cwd=self._workdir,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        return done.stdout.strip() if done.returncode == 0 else None


class CheckRunner:
    """Runs `checks.commands` in order and builds the failure feedback (README 6.4)."""

    def __init__(
        self,
        config: ChecksConfig,
        workdir: Path,
        logs_dir: Path,
        *,
        runner: ProcessRunner | None = None,
        environment: CheckEnvironment | None = None,
    ) -> None:
        self._config = config
        self._workdir = workdir
        self._logs_dir = logs_dir
        self._runner = runner or ProcessRunner()
        self._environment = environment or CheckEnvironment(config.pass_env)
        self._tree = TreeFingerprint(workdir, exclude=logs_dir)

    def run(self) -> CheckReport:
        """Run every check, even after a failure, so feedback covers all of them."""
        results = [self._run_check(index, spec) for index, spec in enumerate(self._config.commands)]
        return self._report(results)

    def run_setup(self, commands: Sequence[CommandSpec]) -> CheckReport:
        """Run setup commands in order, stopping at the first failure."""
        results: list[CheckResult] = []
        for index, spec in enumerate(commands):
            result = self._run_once(spec, self._log_path("setup", index, spec))
            results.append(result)
            if not result.passed:
                break
        return self._report(results)

    def _run_check(self, index: int, spec: CommandSpec) -> CheckResult:
        before = self._tree.take() if spec.rerun_if_tree_changed else None
        result = self._run_once(spec, self._log_path("check", index, spec))
        if not spec.rerun_if_tree_changed or result.passed or result.timed_out:
            return result
        after = self._tree.take()
        if before is None or after is None or before == after:
            return result
        # Formatters such as pre-commit fix files and fail once; the re-run judges the fixed tree.
        rerun = self._run_once(spec, self._log_path("check", index, spec, suffix="-rerun"))
        return CheckResult(
            name=rerun.name,
            command=rerun.command,
            exit_code=rerun.exit_code,
            timed_out=rerun.timed_out,
            duration_s=result.duration_s + rerun.duration_s,
            log_path=rerun.log_path,
            reran=True,
        )

    def _run_once(self, spec: CommandSpec, log_path: Path) -> CheckResult:
        outcome: ProcessResult = self._runner.run(
            spec.run,
            env=self._environment.for_command(spec),
            cwd=self._workdir,
            timeout=parse_duration(spec.timeout),
            log_path=log_path,
        )
        return CheckResult(
            name=spec.name or Path(spec.run[0]).name,
            command=shlex.join(spec.run),
            exit_code=outcome.exit_code,
            timed_out=outcome.timed_out,
            duration_s=outcome.duration_s,
            log_path=outcome.log_path,
        )

    def _log_path(self, kind: str, index: int, spec: CommandSpec, suffix: str = "") -> Path:
        slug = (
            re.sub(r"[^A-Za-z0-9_.-]+", "-", spec.name or Path(spec.run[0]).name).strip("-")
            or "cmd"
        )
        return self._logs_dir / f"{kind}-{index}-{slug}{suffix}.log"

    def _report(self, results: list[CheckResult]) -> CheckReport:
        failing = [result for result in results if not result.passed]
        feedback = "".join(self._feedback_block(result) for result in failing)
        return CheckReport(passed=not failing, results=results, feedback=feedback)

    def _feedback_block(self, result: CheckResult) -> str:
        """`\\n<command> (exit <rc>)\\n` followed by the log tail (README 6.4)."""
        status = "timed out" if result.timed_out else f"exit {result.exit_code}"
        tail = _tail(result.log_path, self._config.feedback_tail_lines)
        return f"\n{result.command} ({status})\n{tail}"


def _tail(path: Path, lines: int) -> str:
    try:
        text = path.read_bytes().decode("utf-8", errors="replace")
    except OSError:
        return ""
    kept = text.splitlines()[-lines:] if lines > 0 else []
    return "".join(f"{line}\n" for line in kept)
