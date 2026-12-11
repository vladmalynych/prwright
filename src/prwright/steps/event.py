"""`event`: issues opened, reopened and closed (README 6.1)."""

from __future__ import annotations

import logging
from typing import Any

from prwright.context import RunContext
from prwright.markers import Label
from prwright.proposals import (
    Dispatch,
    Noop,
    ProjectLabels,
    ProposalSet,
    TickCriteria,
    UpsertStatusComment,
)
from prwright.state import Role, utcnow
from prwright.steps.support import build_follow_ups, merged_follow_ups, post_follow_ups

log = logging.getLogger("prwright.steps.event")


class EventStep:
    """Starts planning for owner issues and wakes advance when a slice closes."""

    def __init__(self, ctx: RunContext) -> None:
        self._ctx = ctx
        self._github = ctx.github

    def handle(self, event: dict[str, Any]) -> ProposalSet:
        issue = event.get("issue") or {}
        number = int(issue.get("number", 0))
        out = ProposalSet(step="event", run_id=self._ctx.run_id, target={"issue": number})
        action = event.get("action")
        reason: str | None
        if (event.get("sender") or {}).get("type") == "Bot":
            reason = "sender is a Bot (R-ID-2)"
        elif action in ("opened", "reopened"):
            reason = self._opened(out, number, (issue.get("user") or {}).get("login"))
        elif action == "closed":
            reason = self._closed(out, number)
        else:
            reason = f"action {action!r} is not handled"
        if reason is not None:
            log.info("ignoring issues event on #%d: %s", number, reason)
            out.add(Noop(id=out.next_id(), reason=reason))
        return out

    def _opened(self, out: ProposalSet, number: int, author: str | None) -> str | None:
        """Write the initial state and dispatch the brief (owner issues only)."""
        if author != self._ctx.config.repository.owner:
            return "issue author is not the repository owner"
        patch: dict[str, Any] = {"phase": "planning"}
        status_line = ""
        if self._ctx.store.load(number) is None:
            parent = self._github.get_parent(number)
            patch["role"] = (Role.SLICE if parent else Role.SINGLE).value
            patch["parent"] = parent.number if parent else None
            # Only a new top-level issue: slices inherit the parent's approval, and a
            # reopened issue keeps whatever approval or halt it had.
            if parent is None and self._ctx.config.cascade.auto_approve:
                patch["approved"] = {"by": author, "comment_id": None, "at": utcnow().isoformat()}
                status_line = f"approved automatically (opened by @{author})"
        status = out.add(
            UpsertStatusComment(
                id=out.next_id(), issue=number, state_patch=patch, status_line=status_line
            )
        )
        out.add(ProjectLabels(id=out.next_id(), issue=number, depends_on=(status,)))
        out.add(
            Dispatch(
                id=out.next_id(),
                workflow="agent-brief.yml",
                inputs={"issue": str(number)},
                depends_on=(status,),
            )
        )
        return None

    def _closed(self, out: ProposalSet, number: int) -> str | None:
        """Finish an owner-merged PR; a closed slice also wakes its parent."""
        parent = self._github.get_parent(number)
        ticked = self._after_owner_merge(out, number, parent.number if parent else number)
        if parent is None:
            return None if ticked else "closed issue has no parent"
        loaded = self._ctx.store.load(parent.number)
        managed = (loaded is not None and loaded.state.role == Role.PARENT) or parent.has_label(
            Label.PLAN_SPLIT
        )
        if not managed:
            return None if ticked else f"parent #{parent.number} is not a managed split"
        out.add(
            Dispatch(
                id=out.next_id(),
                workflow="agent-advance.yml",
                inputs={"target": str(parent.number)},
            )
        )
        return None

    def _after_owner_merge(self, out: ProposalSet, number: int, feature: int) -> bool:
        """When the owner merged the agent PR, tick the criteria an approving review
        proved and post its follow-ups on `feature`. True when anything was proposed.

        An App merge sends a bot event, which never reaches here; the `ci` step does both.
        """
        loaded = self._ctx.store.load(number)
        pr_info = loaded.state.pr if loaded is not None else None
        if pr_info is None or not (pr_info.passed or pr_info.follow_ups):
            return False
        pull = self._github.find_pr_by_head(self._ctx.branch_for(number))
        if pull is None or not pull.merged:
            return False
        acted = False
        if pr_info.last_result == "approved" and pr_info.passed:
            out.add(TickCriteria(id=out.next_id(), issue=number, brief_acs=tuple(pr_info.passed)))
            acted = True
        if post_follow_ups(out, feature, pull.number, pr_info.follow_ups):
            acted = True
            if feature == number and loaded is not None:
                items = merged_follow_ups(pr_info.follow_ups)
                build_follow_ups(self._ctx, out, number, loaded.state, items)
        return acted
