"""`ci`: react to the CI workflow finishing on an agent PR (README 6.8).

The trigger is a `workflow_run: completed` event of `ci.workflow`. The step acts only on
the open, same-repo agent PR whose head is exactly the commit CI ran on, and only while
no implement run for its issue is in flight:

* **passed** - with `ci.auto_merge` on, merge a ready PR the reviewer approved, mark the
  issue merged, post the review's follow-ups on the feature issue (the parent, or the
  issue itself) and advance its parent. The merge closes the slice as the App, and
  prwright ignores bot-sent `issues: closed` events, so this step advances the cascade.
* **failed** - re-run the failed jobs up to `ci.reruns` times (flaky tests, a lost
  runner); then start up to `ci.max_fixes` fix rounds with the CI log attached; then hand
  the PR to the owner: convert it to a draft, mention them and halt the cascade.
"""

from __future__ import annotations

import logging
from typing import Any

from prwright.context import RunContext
from prwright.gates import parse_agent_branch
from prwright.markers import Label
from prwright.models import PullRequest
from prwright.proposals import (
    ConvertToDraft,
    Dispatch,
    MergePr,
    Noop,
    PostReportComment,
    ProposalSet,
    RerunFailedJobs,
    TickCriteria,
)
from prwright.snapshot import SnapshotBuilder
from prwright.state import BotState, HaltReason, Phase, utcnow
from prwright.steps.support import (
    ProposalBuilder,
    build_follow_ups,
    merged_follow_ups,
    post_follow_ups,
)

log = logging.getLogger("prwright.steps.ci")

FAILED = frozenset({"failure", "timed_out"})
IMPLEMENT_WORKFLOW = "agent-implement.yml"


class CiStep:
    """Merges, re-runs or fixes an agent PR after its CI run (README 6.8)."""

    def __init__(self, ctx: RunContext) -> None:
        self._ctx = ctx
        self._github = ctx.github
        self._cfg = ctx.config.ci

    def handle(self, event: dict[str, Any]) -> ProposalSet:
        run = event.get("workflow_run") or {}
        issue = parse_agent_branch(str(run.get("head_branch") or "")) or 0
        out = ProposalBuilder("ci", self._ctx.run_id, {"issue": issue})
        reason = self._decide(out, run, issue)
        if reason is not None:
            log.info("ci: nothing to do for run %s: %s", run.get("id"), reason)
            out.set.add(Noop(id=out.set.next_id(), reason=reason))
        return out.set

    # --- decision ------------------------------------------------------------------------

    def _decide(self, out: ProposalBuilder, run: dict[str, Any], issue: int) -> str | None:
        if run.get("name") != self._cfg.workflow:
            return f"workflow {run.get('name')!r} is not ci.workflow {self._cfg.workflow!r}"
        if run.get("event") != "pull_request":
            return f"event {run.get('event')!r} is not pull_request"
        branch = str(run.get("head_branch") or "")
        if not issue or branch != self._ctx.branch_for(issue):
            return f"{branch!r} is not an agent branch"
        if not SnapshotBuilder(self._github, self._ctx.store, self._ctx.config).kill_switch_on():
            return "kill switch is off"

        pull = self._github.find_pr_by_head(branch)
        if pull is None or not pull.is_open:
            return f"no open PR for {branch}"
        if pull.cross_repo or pull.base_branch != self._ctx.config.repository.default_branch:
            return f"#{pull.number} is not a same-repo PR into the default branch"
        if pull.head_sha != run.get("head_sha"):
            return f"the head of #{pull.number} moved after this run"

        loaded = self._ctx.store.load(issue)
        if loaded is None:
            return f"#{issue} is not managed"
        state = loaded.state
        if state.run is not None and state.run.result is None:
            return f"a run for #{issue} is already queued or running"
        if self._github.get_issue(issue).has_label(self._ctx.config.security.stop_label):
            return f"#{issue} carries {self._ctx.config.security.stop_label}"
        parent = self._github.get_parent(issue)
        cascade = parent.number if parent is not None else issue
        cascade_state = state if cascade == issue else self._state(cascade)
        halt = cascade_state.halted if cascade_state is not None else None
        # A draft-PR halt clears once the owner marks this PR ready (README 6.3).
        if halt is not None and not (halt.auto_clear and not pull.draft):
            return f"#{cascade} is halted ({halt.reason.value})"

        conclusion = run.get("conclusion")
        if conclusion == "success":
            return self._passed(out, issue, parent.number if parent else None, state, pull)
        if conclusion in FAILED:
            return self._failed(out, issue, cascade, state, pull, run)
        return f"conclusion {conclusion!r} needs no action"

    def _state(self, issue: int) -> BotState | None:
        loaded = self._ctx.store.load(issue)
        return loaded.state if loaded is not None else None

    # --- CI passed -----------------------------------------------------------------------

    def _passed(
        self,
        out: ProposalBuilder,
        issue: int,
        parent: int | None,
        state: BotState,
        pull: PullRequest,
    ) -> str | None:
        if not self._cfg.auto_merge:
            return "ci.auto_merge is off; the owner merges"
        if pull.draft:
            return f"#{pull.number} is a draft; the owner decides"
        if Label.READY_FOR_HUMAN not in pull.labels:
            return f"#{pull.number} is not labelled {Label.READY_FOR_HUMAN}"
        if Label.DEPS_CHANGE in pull.labels:
            return f"#{pull.number} changes dependencies; the owner merges"
        if state.pr is None or state.pr.last_result != "approved":
            return f"the reviewer did not approve #{pull.number}"
        merge = out.set.add(
            MergePr(id=out.set.next_id(), pr=pull.number, issue=issue, head_sha=pull.head_sha)
        )
        if state.pr.passed:
            out.set.add(
                TickCriteria(
                    id=out.set.next_id(),
                    issue=issue,
                    brief_acs=tuple(state.pr.passed),
                    depends_on=(merge,),
                )
            )
        status = out.status_and_labels(
            issue,
            {"phase": Phase.MERGED.value, "halted": None},
            line=f"merged #{pull.number} after CI passed",
            depends_on=(merge,),
        )
        post_follow_ups(
            out.set, parent or issue, pull.number, state.pr.follow_ups, depends_on=(merge,)
        )
        if parent is not None:
            out.advance(parent, depends_on=(status,))
        else:  # a single issue is done once merged; a split feature at its acceptance
            items = merged_follow_ups(state.pr.follow_ups)
            build_follow_ups(self._ctx, out.set, issue, state, items, depends_on=(merge,))
        return None

    # --- CI failed -----------------------------------------------------------------------

    def _failed(
        self,
        out: ProposalBuilder,
        issue: int,
        cascade: int,
        state: BotState,
        pull: PullRequest,
        run: dict[str, Any],
    ) -> str | None:
        run_id = int(run["id"])
        attempt = int(run.get("run_attempt") or 1)
        run_url = str(run.get("html_url") or "")
        if attempt <= self._cfg.reruns:
            out.set.add(RerunFailedJobs(id=out.set.next_id(), run_id=run_id))
            return None

        if state.ci_fixes < self._cfg.max_fixes:
            fix = state.ci_fixes + 1
            status = out.status_and_labels(
                issue,
                {
                    "ci_fixes": fix,
                    "phase": Phase.QUEUED.value,
                    "run": {
                        "kind": "fix",
                        "run_id": 0,  # dispatched; the implement run reports its own id
                        "attempt": 1,
                        "started_at": utcnow().isoformat(),
                        "result": None,
                    },
                },
                line=f"CI failed on #{pull.number}; fix round {fix} of {self._cfg.max_fixes}",
            )
            out.set.add(
                Dispatch(
                    id=out.set.next_id(),
                    workflow=IMPLEMENT_WORKFLOW,
                    inputs={"issue": str(issue), "pr": str(pull.number), "ci_run": str(run_id)},
                    depends_on=(status,),
                )
            )
            return None

        detail = (
            f"CI still fails on #{pull.number} after {self._cfg.max_fixes} automatic fix "
            f"round(s): {run_url}"
        )
        draft = out.set.add(ConvertToDraft(id=out.set.next_id(), pr=pull.number))
        out.set.add(
            PostReportComment(
                id=out.set.next_id(),
                issue=pull.number,
                body=(
                    f"CI failed on this PR again ({run_url}) and the automatic fix rounds are "
                    "used up, so it is a draft now. Fix it, or comment `/ai-fix <what to "
                    "change>`; marking it ready and merging it is yours."
                ),
                mention_owner=True,
                depends_on=(draft,),
            )
        )
        out.halt(cascade, HaltReason.CI_FAILED, detail, line=f"halted: {detail}")
        return None
