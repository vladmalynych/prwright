"""Fixed marker strings and label names (README 5.9, 5.14)."""

from __future__ import annotations

from enum import StrEnum

STATUS_MARKER = "<!-- prwright:status v1 -->"
STATE_OPEN = "<!-- prwright:state"
STATE_CLOSE = "-->"
BRIEF_MARKER = "<!-- prwright:brief v1 -->"
LEGACY_BRIEF_MARKER = "<!-- issue-enhancer -->"
ANY_BOT_MARKER = "prwright:"


def report_marker(pr: int, run_id: int) -> str:
    return f"<!-- prwright:report v1 pr={pr} run={run_id} -->"


def pr_marker(issue: int, run_id: int) -> str:
    return f"<!-- prwright:pr v1 issue={issue} run={run_id} -->"


def slice_marker(parent: int, k: int, n: int) -> str:
    return f"<!-- prwright:slice v1 parent={parent} k={k} n={n} -->"


def follow_ups_marker(feature: int) -> str:
    return f"<!-- prwright:follow-ups v1 of={feature} -->"


def validation_marker(round_: int) -> str:
    return f"<!-- prwright:validation v1 round={round_} -->"


class Label(StrEnum):
    """Bot-owned projection labels plus the owner-input `ai:stop`."""

    PLAN_READY = "plan:ready"
    PLAN_NEEDS_INFO = "plan:needs-info"
    PLAN_BLOCKED = "plan:blocked"
    PLAN_SPLIT = "plan:split"
    APPROVED = "ai:approved"
    VALIDATING = "ai:validating"
    AI_NEEDS_HUMAN = "ai:needs-human"
    RUNNING = "agent:running"
    HAS_PR = "agent:pr"
    READY_FOR_HUMAN = "agent:ready-for-human"
    AGENT_NEEDS_HUMAN = "agent:needs-human"
    DEPS_CHANGE = "agent:deps-change"
    STOP = "ai:stop"


#: Labels the projection may add or remove. `ai:stop` is owner input, never touched.
PROJECTION_LABELS: frozenset[str] = frozenset(label.value for label in Label) - {Label.STOP.value}

LABEL_COLOR = "5319E7"
