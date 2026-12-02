"""`advance(target)`: turn the reconciler's decision into proposals (README 6.3).

All decisions live in the pure `Reconciler`; this step only reads a snapshot and
maps the chosen `Step` onto status patches, labels and one dispatch.
"""

from __future__ import annotations

from typing import Any

from prwright.context import RunContext
from prwright.proposals import Dispatch, ProjectLabels, ProposalSet, UpsertStatusComment
from prwright.reconciler import Brief, Halt, Implement, Noop, Reconciler, Step, Validate
from prwright.snapshot import IssueSnapshot, SnapshotBuilder
from prwright.state import Phase, Role, utcnow


def halt_patch(step: Halt) -> dict[str, Any]:
    """State patch that halts the target with `step.reason` (README 4.3)."""
    return {
        "phase": Phase.HALTED.value,
        "halted": {
            "reason": step.reason.value,
            "detail": step.detail,
            "at": utcnow().isoformat(),
            "auto_clear": step.reason.clears_automatically,
        },
    }


class AdvanceStep:
    """Plans the next step for a parent or single issue and returns its proposals."""

    def __init__(self, ctx: RunContext, reconciler: Reconciler | None = None) -> None:
        self._ctx = ctx
        self._github = ctx.github
        self._reconciler = reconciler or Reconciler()
        self._snapshots = SnapshotBuilder(ctx.github, ctx.store, ctx.config)

    def run(self, target: int) -> ProposalSet:
        target = self._resolve(target)
        snap = self._snapshots.build(target)
        step = self._reconciler.plan(snap)
        out = ProposalSet(step="advance", run_id=self._ctx.run_id, target={"issue": target})

        # A clearable halt is cleared on any step that does not halt again (README 6.3).
        base: dict[str, Any] = {}
        if not isinstance(step, Halt) and self._reconciler.halt_clears(snap):
            base["halted"] = None

        touched = self._propose(out, snap, step, base)
        for issue in touched:
            deps = tuple(p.id for p in out.proposals if p.kind == "upsert_status_comment")
            out.add(ProjectLabels(id=out.next_id(), issue=issue, depends_on=deps))
        return out

    def _resolve(self, target: int) -> int:
        """A slice (or fix slice) is advanced through its parent."""
        parent = self._github.get_parent(target)
        return parent.number if parent is not None else target

    def _propose(
        self, out: ProposalSet, snap: IssueSnapshot, step: Step, base: dict[str, Any]
    ) -> list[int]:
        """Add the status patches and dispatch for `step`; return the touched issues."""
        target = snap.issue.number
        progress = Phase.ADVANCING if snap.is_parent else None

        if isinstance(step, Halt):
            self._status(out, target, halt_patch(step), "")
            return [target]
        if isinstance(step, Noop):
            if snap.state.status_comment_id is None and not base:
                return []  # not a managed issue yet; nothing to refresh
            self._status(out, target, base, f"`{snap.state.phase.value}` · {step.reason}")
            return [target]
        if isinstance(step, Validate):
            status = self._status(
                out,
                target,
                {**base, "phase": Phase.VALIDATING.value},
                "validating the merged slices",
            )
            self._dispatch(out, "agent-validate.yml", {"parent": str(target)}, status)
            return [target]
        if isinstance(step, Brief):
            return self._brief_or_implement(
                out,
                snap,
                step.issue,
                base,
                progress,
                child_patch={"phase": Phase.PLANNING.value},
                workflow="agent-brief.yml",
                line=f"planning #{step.issue}",
            )
        assert isinstance(step, Implement)
        run = {
            "kind": "implement",
            "run_id": 0,  # 0 = dispatched, real id unknown until the implement run reports
            "attempt": 1,
            "started_at": utcnow().isoformat(),
            "result": None,
        }
        return self._brief_or_implement(
            out,
            snap,
            step.issue,
            base,
            progress,
            child_patch={"phase": Phase.QUEUED.value, "run": run},
            workflow="agent-implement.yml",
            line=f"implementing #{step.issue}",
        )

    def _brief_or_implement(
        self,
        out: ProposalSet,
        snap: IssueSnapshot,
        child: int,
        base: dict[str, Any],
        progress: Phase | None,
        *,
        child_patch: dict[str, Any],
        workflow: str,
        line: str,
    ) -> list[int]:
        target = snap.issue.number
        if child == target:
            status = self._status(out, target, {**base, **child_patch}, line)
            self._dispatch(out, workflow, {"issue": str(child)}, status)
            return [target]
        parent_patch = {**base, "phase": progress.value} if progress else base
        parent_status = self._status(out, target, parent_patch, line)
        slice_patch = dict(child_patch)
        if not self._has_state(snap, child):
            slice_patch.update(role=Role.SLICE.value, parent=target)
        child_status = self._status(out, child, slice_patch, "")
        self._dispatch(out, workflow, {"issue": str(child)}, parent_status, child_status)
        return [target, child]

    @staticmethod
    def _has_state(snap: IssueSnapshot, issue: int) -> bool:
        return any(s.issue.number == issue and s.state is not None for s in snap.slices)

    @staticmethod
    def _status(out: ProposalSet, issue: int, patch: dict[str, Any], line: str) -> str:
        return out.add(
            UpsertStatusComment(id=out.next_id(), issue=issue, state_patch=patch, status_line=line)
        )

    @staticmethod
    def _dispatch(out: ProposalSet, workflow: str, inputs: dict[str, str], *deps: str) -> None:
        out.add(Dispatch(id=out.next_id(), workflow=workflow, inputs=inputs, depends_on=deps))
