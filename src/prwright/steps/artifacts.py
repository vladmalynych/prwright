"""The per-run artifact directory handed from a work job to its apply job (README 5.11).

The work job writes `run.json`, `agent.patch`, `report.md` and `result.txt` after
every phase (the checkpoint that preserves lost-runner recovery, #48). The apply job
reads the same files back as **untrusted** input (R-ARCH-3): `run.json` is re-validated
by its pydantic model, and every text file is size-capped on read.
"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from prwright import __version__
from prwright.errors import ContractViolation
from prwright.gates import GateReport
from prwright.state import SanitizerCounts, utcnow

RunKind = Literal["implement", "fix", "brief", "validate"]
RunResult = Literal["approved", "needs-human", "error", "ok", "accept", "reject"]
RoundPhase = Literal["enhancer", "developer", "checks", "reviewer", "acceptance"]

#: Seed values before round 0 (README 5.11, [Current]).
SEED_LAST_CHECKS = "not run (setup failed)"
#: Text files larger than this are refused on read: they are untrusted input.
MAX_TEXT_BYTES = 1_048_576


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


class RunMeta(_Model):
    id: int
    url: str = ""
    workflow: str = ""


class RunTarget(_Model):
    repo: str
    kind: RunKind
    issue: int
    parent: int | None = None
    pr: int | None = None


class EngineInfo(_Model):
    name: str
    version: str = ""
    model: str | None = None


class CheckEntry(_Model):
    name: str
    command: str
    exit: int
    timed_out: bool = False
    duration_s: float = 0.0
    rerun: bool = False


class RoundRecord(_Model):
    """One phase of one round. Agent phases fill the agent fields, checks fill `results`."""

    n: int
    phase: RoundPhase
    duration_s: float = 0.0
    agent: str | None = None
    model: str | None = None
    status: str | None = None
    exit_code: int | None = None
    steps: int = 0
    tokens_out: int = 0
    tokens_out_max: int = 0
    peak_context: int = 0
    subagent_calls: int = 0
    results: list[CheckEntry] = Field(default_factory=list)
    verdict: str | None = None
    must: int = 0
    repeat: int = 0
    follow_up: int = 0
    violation: str | None = None


class CheckpointInfo(_Model):
    after_round: int = 0
    interrupted: bool = True  # true until the run finishes; a lost runner leaves it set


class GatesSummary(_Model):
    patch_bytes: int = 0
    files: int = 0
    lines_added: int = 0
    lines_removed: int = 0
    protected_hits: list[str] = Field(default_factory=list)
    deps_changed: list[str] = Field(default_factory=list)
    test_harness_changed: list[str] = Field(default_factory=list)
    secret_hits: int = 0
    shape_violations: list[str] = Field(default_factory=list)

    @classmethod
    def from_report(cls, report: GateReport, secret_hits: int = 0) -> GatesSummary:
        return cls(
            patch_bytes=report.patch_bytes,
            files=len(report.files),
            lines_added=report.lines_added,
            lines_removed=report.lines_removed,
            protected_hits=list(report.protected_hits),
            deps_changed=list(report.deps_changed),
            test_harness_changed=list(report.test_harness_changed),
            secret_hits=secret_hits,
            shape_violations=list(report.shape_violations),
        )


class Timing(_Model):
    started_at: datetime = Field(default_factory=utcnow)
    finished_at: datetime | None = None
    duration_s: float | None = None


class CriterionCheck(_Model):
    """One brief criterion the reviewer proved, with its evidence (V-REV-5). Agent text."""

    id: str
    text: str
    evidence: str


class RunRecord(_Model):
    """`run.json`, simplified from README 5.11."""

    schema_version: Literal[1] = 1
    bot_version: str = __version__
    run: RunMeta
    target: RunTarget
    base_sha: str | None = None
    head_sha: str | None = None
    engine: EngineInfo | None = None
    rounds: list[RoundRecord] = Field(default_factory=list)
    result: RunResult = "error"
    reason: str | None = None
    fixes_used: int = 0
    max_fixes: int | None = None
    last_checks: str = SEED_LAST_CHECKS
    checkpoint: CheckpointInfo = Field(default_factory=CheckpointInfo)
    gates: GatesSummary | None = None
    sanitizer: SanitizerCounts = Field(default_factory=SanitizerCounts)
    timing: Timing = Field(default_factory=Timing)
    #: Non-blocking reviewer findings, copied into the PR body (V-REV-2). Agent text.
    follow_ups: list[str] = Field(default_factory=list)
    #: Fixed notes from the loop, such as "No progress after fix.".
    notes: list[str] = Field(default_factory=list)
    #: Acceptance criterion ids the validate run asked about (README 5.8).
    criteria: list[str] = Field(default_factory=list)
    #: The brief criteria the approving review proved, in brief order (V-REV-5).
    acceptance: list[CriterionCheck] = Field(default_factory=list)

    def finish(self) -> None:
        """Mark the run complete: the next checkpoint is the final one."""
        now = utcnow()
        self.checkpoint.interrupted = False
        self.timing.finished_at = now
        self.timing.duration_s = round((now - self.timing.started_at).total_seconds(), 1)

    def result_text(self) -> str:
        """`result.txt`: today's three lines (README 5.10, 5.11)."""
        return (
            f"Result: {self.result}\n"
            f"Fixes used: {self.fixes_used}\n"
            f"Last checks: {self.last_checks}\n"
        )


class RunArtifacts:
    """Reads and writes the files of one run directory (README 5.11)."""

    RUN_JSON = "run.json"
    PATCH = "agent.patch"
    REPORT = "report.md"
    RESULT = "result.txt"
    BRIEF = "brief.md"
    CHECKS_LOG = "checks.log"

    def __init__(self, directory: Path) -> None:
        self.dir = directory

    def path(self, name: str) -> Path:
        return self.dir / name

    # --- writing (work job) --------------------------------------------------------

    def checkpoint(
        self, record: RunRecord, *, patch: bytes | None = None, report: str | None = None
    ) -> None:
        """Write `run.json`, `result.txt` and, when given, `agent.patch` and `report.md`."""
        self.dir.mkdir(parents=True, exist_ok=True)
        if patch is not None:
            self.path(self.PATCH).write_bytes(patch)
        if report is not None:
            self.write_text(self.REPORT, report)
        self.write_text(self.RESULT, record.result_text())
        self.write_run(record)

    def write_run(self, record: RunRecord) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        self.write_text(self.RUN_JSON, record.model_dump_json(indent=2))

    def write_text(self, name: str, text: str) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        self.path(name).write_text(text, encoding="utf-8")

    # --- reading (apply job, untrusted) ---------------------------------------------

    def read_run(self) -> RunRecord:
        """Load and re-validate `run.json`; anything malformed is a contract violation."""
        raw = self.read_text(self.RUN_JSON)
        if raw is None:
            raise ContractViolation(f"{self.RUN_JSON} is missing from the run artifact")
        try:
            return RunRecord.model_validate(json.loads(raw))
        except (json.JSONDecodeError, ValidationError) as exc:
            raise ContractViolation(f"{self.RUN_JSON} is malformed: {exc}") from exc

    def read_text(self, name: str) -> str | None:
        """Return the file as UTF-8 text, None if it is absent; refuse oversized files."""
        path = self.path(name)
        if not path.is_file():
            return None
        if path.stat().st_size > MAX_TEXT_BYTES:
            raise ContractViolation(f"{name} is larger than {MAX_TEXT_BYTES} bytes")
        return path.read_bytes().decode("utf-8", errors="replace")

    def patch_path(self) -> Path:
        """Path of `agent.patch`, created empty if the run never wrote one."""
        path = self.path(self.PATCH)
        if not path.exists():
            self.dir.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"")
        return path
