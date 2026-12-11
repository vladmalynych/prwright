"""`BotState` and its codec for the hidden block in the status comment (README 4.2-4.3).

The state is the single source of truth for orchestration. Labels are derived
from it (see `labels.py`). The codec never guesses: a block it cannot decode
raises `StateCorrupt`.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from prwright.errors import StateCorrupt
from prwright.markers import STATE_CLOSE, STATE_OPEN, STATUS_MARKER

MAX_STATE_BYTES = 16 * 1024
MAX_HISTORY = 20


def utcnow() -> datetime:
    return datetime.now(UTC)


class Role(StrEnum):
    SINGLE = "single"
    PARENT = "parent"
    SLICE = "slice"
    FIX = "fix"


class Phase(StrEnum):
    NEW = "new"
    PLANNING = "planning"
    PLANNED = "planned"
    WAITING_APPROVAL = "waiting-approval"
    QUEUED = "queued"
    IMPLEMENTING = "implementing"
    PR_OPEN = "pr-open"
    MERGED = "merged"
    ADVANCING = "advancing"
    VALIDATING = "validating"
    DONE = "done"
    HALTED = "halted"
    STOPPED = "stopped"


class HaltReason(StrEnum):
    NEEDS_INFO = "needs_info"
    BLOCKED = "blocked"
    SLICE_NOT_PLANNED = "slice_not_planned"
    PR_NEEDS_HUMAN = "pr_needs_human"
    DEPS_CHANGE = "deps_change"
    VALIDATION_EXHAUSTED = "validation_exhausted"
    PROTECTED_PATH = "protected_path"
    SECRET_DETECTED = "secret_detected"
    BUDGET_EXCEEDED = "budget_exceeded"
    NO_UNBLOCKED_SLICE = "no_unblocked_slice"
    CONTRACT_VIOLATION = "contract_violation"
    PUBLISH_FAILED = "publish_failed"
    STATE_CORRUPT = "state_corrupt"
    STOPPED_BY_OWNER = "stopped_by_owner"
    INFRA_ERROR = "infra_error"
    CI_FAILED = "ci_failed"

    @property
    def clears_automatically(self) -> bool:
        """Both clear once no draft agent PR remains (README 6.3, 6.8)."""
        return self in (HaltReason.PR_NEEDS_HUMAN, HaltReason.CI_FAILED)


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Approval(_Model):
    by: str
    comment_id: int | None = None  # None: approved automatically when the owner opened the issue
    at: datetime


class BriefInfo(_Model):
    status: Literal["plan:ready", "plan:needs-info", "plan:blocked", "plan:split"]
    comment_id: int | None = None
    base_sha: str | None = None
    at: datetime
    run_id: int | None = None


class SliceRef(_Model):
    k: int
    issue: int
    id: int
    title: str


class RunInfo(_Model):
    kind: Literal["implement", "fix", "brief", "validate"]
    run_id: int
    attempt: int = 1
    started_at: datetime
    result: str | None = None


class PrInfo(_Model):
    number: int
    branch: str
    head_sha: str | None = None
    draft: bool = False
    last_result: str | None = None
    #: Brief criteria the approving review proved; ticked on the issue at merge.
    passed: list[str] = Field(default_factory=list)
    #: The last review's non-blocking findings; posted on the feature issue at merge.
    follow_ups: list[str] = Field(default_factory=list)


class Validation(_Model):
    rounds: int = 0
    validated_sha: str | None = None
    last_verdict: Literal["accept", "reject"] | None = None
    fix_slices: list[int] = Field(default_factory=list)


class Halt(_Model):
    reason: HaltReason
    detail: str = ""
    at: datetime
    auto_clear: bool = False


class SanitizerCounts(_Model):
    html_comments: int = 0
    invisible_chars: int = 0
    truncated_fields: int = 0
    dropped_comments: int = 0


class Transition(_Model):
    at: datetime
    from_: str = Field(alias="from")
    to: str
    by: str

    model_config = ConfigDict(extra="forbid", populate_by_name=True)


class BotState(_Model):
    """Orchestration state of one issue, stored in its status comment."""

    schema_version: Literal[1] = 1
    revision: int = 0
    issue: int
    role: Role
    parent: int | None = None
    status_comment_id: int | None = None
    approved: Approval | None = None
    phase: Phase = Phase.NEW
    brief: BriefInfo | None = None
    slices: list[SliceRef] = Field(default_factory=list)
    split_base_sha: str | None = None
    run: RunInfo | None = None
    pr: PrInfo | None = None
    fix_cycles: int = 0
    ci_fixes: int = 0  # fix rounds started by a failed CI run (README 6.8)
    validation: Validation = Field(default_factory=Validation)
    halted: Halt | None = None
    #: Set on an issue prwright opened to build `#n`'s follow-ups: its own are only posted.
    follow_ups_of: int | None = None
    sanitizer: SanitizerCounts = Field(default_factory=SanitizerCounts)
    history: list[Transition] = Field(default_factory=list)

    def move_to(self, phase: Phase, by: str) -> None:
        """Change phase and record the transition, keeping the last 20 entries."""
        if phase == self.phase:
            return
        self.history.append(
            Transition.model_validate(
                {"at": utcnow(), "from": self.phase.value, "to": phase.value, "by": by}
            )
        )
        self.history = self.history[-MAX_HISTORY:]
        self.phase = phase

    def halt(self, reason: HaltReason, detail: str, by: str) -> None:
        self.halted = Halt(
            reason=reason, detail=detail, at=utcnow(), auto_clear=reason.clears_automatically
        )
        self.move_to(Phase.HALTED, by)

    def clear_halt(self) -> None:
        self.halted = None


class StateCodec:
    """Encodes `BotState` into, and decodes it from, a status comment body (R-STATE-1)."""

    @staticmethod
    def encode(state: BotState) -> str:
        data = state.model_dump(mode="json", by_alias=True, exclude_none=True)
        text = json.dumps(data, ensure_ascii=True, sort_keys=True, separators=(",", ":"))
        text = text.replace("&", "\\u0026").replace("<", "\\u003c").replace(">", "\\u003e")
        if len(text.encode()) > MAX_STATE_BYTES:
            raise StateCorrupt(f"state block is {len(text)} bytes, limit {MAX_STATE_BYTES}")
        return f"{STATE_OPEN}\n{text}\n{STATE_CLOSE}"

    @staticmethod
    def decode(comment_body: str) -> BotState:
        start = comment_body.rfind(STATE_OPEN)
        if start < 0:
            raise StateCorrupt("no state block in status comment")
        payload_start = start + len(STATE_OPEN)
        end = comment_body.find(STATE_CLOSE, payload_start)
        if end < 0:
            raise StateCorrupt("state block is not terminated")
        try:
            return BotState.model_validate(json.loads(comment_body[payload_start:end]))
        except (json.JSONDecodeError, ValidationError) as exc:
            raise StateCorrupt(f"cannot decode state block: {exc}") from exc

    @staticmethod
    def is_status_comment(body: str) -> bool:
        return body.startswith(STATUS_MARKER)
