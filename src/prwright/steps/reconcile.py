"""`reconcile`: the scheduled sweep that repairs drift (README 6.7).

For every managed open issue it re-projects labels, ends runs whose workflow run is
gone (R4, R9), and advances approved parents that are not halted (R10).
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime

from prwright.config import parse_duration
from prwright.context import RunContext
from prwright.errors import GitHubError
from prwright.proposals import ProjectLabels, ProposalSet, UpsertStatusComment
from prwright.state import BotState, Role, RunInfo
from prwright.steps.advance import AdvanceStep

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

    def run(self, issues: list[int]) -> list[ProposalSet]:
        sets: list[ProposalSet] = []
        for number in issues:
            loaded = self._ctx.store.load(number)
            if loaded is None:
                log.info("#%d has no status comment; skipping", number)
                continue
            state = loaded.state
            sets.append(self._repair(state))
            if self._should_advance(state):
                sets.append(AdvanceStep(self._ctx).run(number))
        return sets

    def _repair(self, state: BotState) -> ProposalSet:
        out = ProposalSet(step="reconcile", run_id=self._ctx.run_id, target={"issue": state.issue})
        deps: tuple[str, ...] = ()
        if state.run is not None and state.run.result is None and not self._run_alive(state.run):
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

    def _run_alive(self, run: RunInfo) -> bool:
        """`GET /actions/runs/{id}`; a run GitHub does not know is not in progress.

        A dispatched run whose id is not known yet (`run_id == 0`) counts as alive
        until the job timeout has passed since it was queued.
        """
        if run.run_id == 0:
            deadline = run.started_at + parse_duration(self._ctx.config.loop.job_timeout)
            return datetime.now(UTC) < deadline
        run_id = run.run_id
        try:
            return self._github.run_in_progress(run_id)
        except GitHubError as exc:
            log.warning("cannot read run %d, treating it as ended: %s", run_id, exc)
            return False

    @staticmethod
    def _should_advance(state: BotState) -> bool:
        return state.role == Role.PARENT and state.approved is not None and state.halted is None
