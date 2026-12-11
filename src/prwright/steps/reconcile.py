"""`reconcile`: the scheduled sweep that repairs drift (SPEC 6.7).

For every managed open issue it re-projects labels, ends runs whose workflow run is
gone (R4, R9), and advances approved parents that are not halted (R10).
"""

from __future__ import annotations

import logging
from collections.abc import Iterator

from prwright.context import RunContext
from prwright.proposals import ProjectLabels, ProposalSet, UpsertStatusComment
from prwright.state import BotState, Role
from prwright.steps.advance import AdvanceStep
from prwright.steps.support import dead_run_patch

log = logging.getLogger("prwright.steps.reconcile")


class ReconcileStep:
    """Builds one proposal set per issue, plus one advance set per eligible parent."""

    def __init__(self, ctx: RunContext) -> None:
        self._ctx = ctx
        self._github = ctx.github

    def managed_open_issues(self) -> list[int]:
        """`--all`: open issues that carry a bot status comment."""
        return [
            issue.number
            for issue in self._github.list_open_issues()
            if self._ctx.store.load(issue.number) is not None
        ]

    def run(self, issues: list[int]) -> Iterator[ProposalSet]:
        """Every repair first, then the advances.

        Lazy on purpose: the caller applies each set before the next is built, so an
        advance sees its slices' repaired runs instead of waiting another sweep.
        """
        parents: list[int] = []
        for number in issues:
            loaded = self._ctx.store.load(number)
            if loaded is None:
                log.info("#%d has no status comment; skipping", number)
                continue
            yield self._repair(loaded.state)
            if self._should_advance(loaded.state):
                parents.append(number)
        for number in parents:
            yield AdvanceStep(self._ctx).run(number)

    def _repair(self, state: BotState) -> ProposalSet:
        out = ProposalSet(step="reconcile", run_id=self._ctx.run_id, target={"issue": state.issue})
        deps: tuple[str, ...] = ()
        if dead_run_patch(self._ctx, state) is not None:
            assert state.run is not None
            deps = (
                out.add(
                    UpsertStatusComment(
                        id=out.next_id(),
                        issue=state.issue,
                        state_patch={"run": {"result": "error"}},
                        status_line=f"run {state.run.run_id} is no longer in progress",
                    )
                ),
            )
        out.add(ProjectLabels(id=out.next_id(), issue=state.issue, depends_on=deps))
        return out

    @staticmethod
    def _should_advance(state: BotState) -> bool:
        return state.role == Role.PARENT and state.approved is not None and state.halted is None
