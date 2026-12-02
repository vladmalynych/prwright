"""The pure decision function behind `advance` (README 3.5, 6.3).

`Reconciler.plan` reads a frozen snapshot and returns the single next `Step`.
It performs no I/O, so every orchestration decision is unit-testable (goal G3).
"""

from __future__ import annotations

from dataclasses import dataclass

from prwright.markers import Label
from prwright.snapshot import IssueSnapshot, SliceFacts
from prwright.state import HaltReason


@dataclass(frozen=True)
class Noop:
    reason: str


@dataclass(frozen=True)
class Brief:
    issue: int


@dataclass(frozen=True)
class Implement:
    issue: int


@dataclass(frozen=True)
class Validate:
    parent: int


@dataclass(frozen=True)
class Halt:
    target: int
    reason: HaltReason
    detail: str = ""


Step = Noop | Brief | Implement | Validate | Halt

_BRIEF_HALT = {
    "plan:needs-info": HaltReason.NEEDS_INFO,
    "plan:blocked": HaltReason.BLOCKED,
}


class Reconciler:
    """Decides what advance should do next for a parent or a single issue."""

    def plan(self, snap: IssueSnapshot) -> Step:
        target = snap.issue.number
        if not snap.kill_switch_on or snap.stop_label_set:
            return Halt(target, HaltReason.STOPPED_BY_OWNER, "kill switch or ai:stop label")
        if snap.state.approved is None:
            return Noop("waiting for /ai-implement")
        if not snap.issue.is_open:
            return Noop("issue is closed")
        if snap.state.halted is not None and not self.halt_clears(snap):
            return Noop(f"halted: {snap.state.halted.reason.value}")
        return self._plan_parent(snap) if snap.is_parent else self._plan_single(snap)

    @staticmethod
    def halt_clears(snap: IssueSnapshot) -> bool:
        """A `pr_needs_human` halt clears once no draft agent PR remains (README 6.3)."""
        halt = snap.state.halted
        if halt is None or not halt.auto_clear:
            return False
        if snap.is_parent:
            return not any(s.open_pr is not None and s.open_pr.draft for s in snap.slices)
        return snap.open_pr is None or not snap.open_pr.draft

    def _plan_single(self, snap: IssueSnapshot) -> Step:
        target = snap.issue.number
        if snap.open_pr is not None or snap.run_active:
            return Noop("a run or PR is already in progress")
        brief = snap.state.brief
        if brief is None:
            return Brief(target)
        if brief.status == "plan:ready":
            return Implement(target)
        return Halt(
            target,
            _BRIEF_HALT.get(brief.status, HaltReason.CONTRACT_VIOLATION),
            f"brief status is {brief.status}",
        )

    def _plan_parent(self, snap: IssueSnapshot) -> Step:
        target = snap.issue.number
        for s in snap.slices:
            if not s.issue.is_open and s.issue.state_reason != "completed":
                return Halt(
                    target,
                    HaltReason.SLICE_NOT_PLANNED,
                    f"#{s.issue.number} was closed as {s.issue.state_reason}",
                )

        busy = [s for s in snap.slices if s.open_pr is not None or s.run_active]
        if busy:
            pr = busy[0].open_pr
            if pr is not None and pr.draft:
                return Halt(target, HaltReason.PR_NEEDS_HUMAN, f"PR #{pr.number} is a draft")
            return Noop(f"waiting for #{busy[0].issue.number}")  # never double-start

        open_slices = [s for s in snap.slices if s.issue.is_open]
        if not open_slices:
            return Validate(target)

        ready = [s for s in open_slices if not s.open_blockers]
        if not ready:
            return Halt(target, HaltReason.NO_UNBLOCKED_SLICE, "every open slice is blocked")
        return self._plan_slice(target, ready[0])

    @staticmethod
    def _plan_slice(parent: int, s: SliceFacts) -> Step:
        if s.issue.has_label(Label.STOP):
            return Halt(parent, HaltReason.STOPPED_BY_OWNER, f"ai:stop on #{s.issue.number}")
        brief = s.state.brief if s.state is not None else None
        stale = (
            brief is not None
            and s.last_blocker_closed_at is not None
            and brief.at < s.last_blocker_closed_at
        )
        if brief is None or stale:
            return Brief(s.issue.number)  # every brief is written against merged code
        if brief.status == "plan:ready":
            return Implement(s.issue.number)
        return Halt(
            parent,
            _BRIEF_HALT.get(brief.status, HaltReason.CONTRACT_VIOLATION),
            f"slice #{s.issue.number} brief is {brief.status}",
        )
