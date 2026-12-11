"""`command`: owner commands in issue and PR comments (SPEC 5.15).

The step only reads; it returns proposals for the Applier. Every check of R-AUTH-1
is repeated here in Python, because the workflow `if:` is only a cheap prefilter.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from typing import Any

from prwright.context import RunContext
from prwright.gates import parse_agent_branch
from prwright.markers import ANY_BOT_MARKER, Label
from prwright.proposals import (
    AddReaction,
    Dispatch,
    Noop,
    PostReportComment,
    ProjectLabels,
    ProposalSet,
    UpsertStatusComment,
)
from prwright.sanitize import Sanitizer
from prwright.state import BotState, Role, utcnow
from prwright.steps.support import dead_run_patch

log = logging.getLogger("prwright.steps.command")

COMMAND = re.compile(r"^/ai-(implement|fix|replan)(?:[ \t]+(.*))?$")
LEGACY_FIX = re.compile(r"^/fix(?:[ \t]+(.*))?$")
ANY_AI_COMMAND = re.compile(r"^/ai-\S*")
MAX_ARGS_BYTES = 4096
HELP = (
    "prwright did not understand this command. Use `/ai-implement` on an issue, "
    "`/ai-fix [request]` on an agent PR or `/ai-replan [note]` on an issue."
)


@dataclass(frozen=True)
class ParsedCommand:
    verb: str  # "implement", "fix" or "replan"
    args: str
    legacy: bool = False


def parse_command(body: str) -> ParsedCommand | None:
    """Parse the first line with the exact grammar of SPEC 5.15; None if it is no command."""
    first, _, remaining = body.partition("\n")
    first = first.rstrip("\r").strip()
    match = COMMAND.match(first)
    if match is not None:
        verb, rest = match.group(1), match.group(2) or ""
        return ParsedCommand(verb, f"{rest}\n{remaining}".strip())
    legacy = LEGACY_FIX.match(first)
    if legacy is not None:
        return ParsedCommand("fix", f"{legacy.group(1) or ''}\n{remaining}".strip(), legacy=True)
    return None


class CommandStep:
    """Turns one `issue_comment: created` event into proposals."""

    def __init__(self, ctx: RunContext) -> None:
        self._ctx = ctx
        self._github = ctx.github
        self._owner = ctx.config.repository.owner

    def handle(self, event: dict[str, Any]) -> ProposalSet:
        issue_data = event.get("issue") or {}
        number = int(issue_data.get("number", 0))
        out = ProposalSet(step="command", run_id=self._ctx.run_id, target={"issue": number})
        comment = event.get("comment") or {}
        reason = self._rejection(event, comment)
        if reason is not None:
            log.info("ignoring comment: %s", reason)
            out.add(Noop(id=out.next_id(), reason=reason))
            return out

        comment_id = int(comment["id"])
        body = str(comment.get("body") or "")
        is_pr = "pull_request" in issue_data
        labels = {str(label.get("name")) for label in issue_data.get("labels") or []}
        command = parse_command(body)

        if command is None:
            if ANY_AI_COMMAND.match(body.lstrip()):
                self._reject(out, comment_id, number, HELP)
            elif not is_pr and Label.PLAN_NEEDS_INFO.value in labels:
                self._dispatch(out, comment_id, "agent-brief.yml", {"issue": str(number)})
            else:
                out.add(Noop(id=out.next_id(), reason="not a command"))
            return out

        if command.verb == "implement":
            self._implement(out, comment_id, number, is_pr, command)
        elif command.verb == "fix":
            self._fix(out, comment_id, number, is_pr, command)
        else:
            self._replan(out, comment_id, number, is_pr, command)
        return out

    # --- authorization (R-AUTH-1) ----------------------------------------------------------

    def _rejection(self, event: dict[str, Any], comment: dict[str, Any]) -> str | None:
        user = comment.get("user") or {}
        sender = event.get("sender") or {}
        if event.get("action", "created") != "created":
            return f"action {event.get('action')!r} is not 'created'"
        if not comment or "id" not in comment:
            return "event has no comment"
        if user.get("login") != self._owner:
            return "comment author is not the repository owner"
        if comment.get("author_association") != "OWNER":
            return "author_association is not OWNER"
        if user.get("type") != "User":
            return "comment author is not a User"
        if sender.get("type") == "Bot":
            return "sender is a Bot"
        if ANY_BOT_MARKER in str(comment.get("body") or ""):
            return "comment carries a prwright marker"
        return None

    # --- verbs -----------------------------------------------------------------------------

    def _implement(
        self, out: ProposalSet, comment_id: int, number: int, is_pr: bool, cmd: ParsedCommand
    ) -> None:
        """Record approval on the parent or single, then advance or brief (SPEC 5.15)."""
        if is_pr or cmd.args:
            self._reject(out, comment_id, number, HELP)
            return
        target, state = self._approval_target(number)
        out.add(AddReaction(id=out.next_id(), comment_id=comment_id, content="eyes"))
        dead = dead_run_patch(self._ctx, state) if state is not None else None
        if (
            state is not None
            and state.approved is not None
            and state.run is not None
            and state.run.result is None
            and dead is None
        ):
            status = out.add(
                UpsertStatusComment(
                    id=out.next_id(), issue=target, status_line="already approved and running"
                )
            )
            out.add(ProjectLabels(id=out.next_id(), issue=target, depends_on=(status,)))
            return

        patch: dict[str, Any] = {
            "approved": {"by": self._owner, "comment_id": comment_id, "at": utcnow().isoformat()},
            "halted": None,
            **(dead or {}),
        }
        repaired = self._repair_slice(out, target, state)
        planned = state is not None and (
            state.role == Role.PARENT
            or (state.brief is not None and state.brief.status in ("plan:ready", "plan:split"))
        )
        if planned:
            workflow, inputs = "agent-advance.yml", {"target": str(target)}
        else:
            patch["phase"] = "planning"
            workflow, inputs = "agent-brief.yml", {"issue": str(target)}
        status = out.add(
            UpsertStatusComment(
                id=out.next_id(),
                issue=target,
                state_patch=patch,
                status_line=f"approved by @{self._owner} (`/ai-implement`)",
            )
        )
        out.add(ProjectLabels(id=out.next_id(), issue=target, depends_on=(status,)))
        dispatch = out.add(
            Dispatch(
                id=out.next_id(), workflow=workflow, inputs=inputs, depends_on=(status, *repaired)
            )
        )
        out.add(
            AddReaction(
                id=out.next_id(), comment_id=comment_id, content="rocket", depends_on=(dispatch,)
            )
        )

    def _repair_slice(
        self, out: ProposalSet, target: int, state: BotState | None
    ) -> tuple[str, ...]:
        """Record the run of a slice that GitHub no longer has, so advance can go on.

        A failed apply leaves its slice "queued"; advance never double-starts a slice
        that looks busy. Advance runs one slice at a time, so at most one is repaired.
        """
        if state is None or state.role != Role.PARENT:
            return ()
        for sub in self._github.list_sub_issues(target):
            loaded = self._ctx.store.load(sub.number) if sub.is_open else None
            if loaded is None or dead_run_patch(self._ctx, loaded.state) is None:
                continue
            return (
                out.add(
                    UpsertStatusComment(
                        id=out.next_id(),
                        issue=sub.number,
                        state_patch={"run": {"result": "error"}},
                        status_line="its run is no longer on GitHub; `/ai-implement` resumes",
                    )
                ),
            )
        return ()

    def _approval_target(self, number: int) -> tuple[int, BotState | None]:
        """A slice has no own approval: act on its parent instead (SPEC 4.3)."""
        loaded = self._ctx.store.load(number)
        state = loaded.state if loaded else None
        if state is None or state.role in (Role.SLICE, Role.FIX):
            parent = self._github.get_parent(number)
            if parent is not None:
                parent_loaded = self._ctx.store.load(parent.number)
                return parent.number, parent_loaded.state if parent_loaded else None
        return number, state

    def _fix(
        self, out: ProposalSet, comment_id: int, number: int, is_pr: bool, cmd: ParsedCommand
    ) -> None:
        """`/ai-fix [request]` on an open agent PR dispatches implement (SPEC 5.15)."""
        issue = self._agent_pr_issue(number) if is_pr else None
        if issue is None:
            self._reject(out, comment_id, number, HELP)
            return
        out.add(AddReaction(id=out.next_id(), comment_id=comment_id, content="eyes"))
        loaded = self._ctx.store.load(issue)
        if loaded is not None and loaded.state.run is not None and loaded.state.run.result is None:
            out.add(
                PostReportComment(
                    id=out.next_id(),
                    issue=number,
                    body=(
                        f"A run for #{issue} is already queued or running; try again after it ends."
                    ),
                )
            )
            return
        inputs = {"issue": str(issue), "pr": str(number), "request_comment": str(comment_id)}
        if cmd.legacy:
            out.add(
                PostReportComment(
                    id=out.next_id(),
                    issue=number,
                    body="`/fix` is deprecated and will be removed; use `/ai-fix` instead.",
                )
            )
        self._dispatch(out, comment_id, "agent-implement.yml", inputs, eyes=False)

    def _agent_pr_issue(self, number: int) -> int | None:
        """The issue of an open, same-repo agent PR on the default branch, else None (R7)."""
        pr = self._github.get_pr(number)
        issue = parse_agent_branch(pr.head_branch)
        valid = (
            pr.is_open
            and not pr.cross_repo
            and pr.base_branch == self._ctx.config.repository.default_branch
            and pr.head_branch == self._ctx.branch_for(issue or 0)
        )
        return issue if valid else None

    def _replan(
        self, out: ProposalSet, comment_id: int, number: int, is_pr: bool, cmd: ParsedCommand
    ) -> None:
        """`/ai-replan [note]` dispatches the brief with the owner's note (SPEC 5.15)."""
        if is_pr:
            self._reject(out, comment_id, number, HELP)
            return
        sanitizer = Sanitizer(self._ctx.config.sanitizer, self._owner)
        note = sanitizer.clean_text(cmd.args, MAX_ARGS_BYTES)
        self._dispatch(out, comment_id, "agent-brief.yml", {"issue": str(number), "note": note})

    # --- building blocks -------------------------------------------------------------------

    @staticmethod
    def _dispatch(
        out: ProposalSet,
        comment_id: int,
        workflow: str,
        inputs: dict[str, str],
        *,
        eyes: bool = True,
    ) -> None:
        """eyes → dispatch → rocket once the dispatch succeeded (SPEC 5.15)."""
        if eyes:
            out.add(AddReaction(id=out.next_id(), comment_id=comment_id, content="eyes"))
        dispatch = out.add(Dispatch(id=out.next_id(), workflow=workflow, inputs=inputs))
        out.add(
            AddReaction(
                id=out.next_id(), comment_id=comment_id, content="rocket", depends_on=(dispatch,)
            )
        )

    @staticmethod
    def _reject(out: ProposalSet, comment_id: int, number: int, reply: str) -> None:
        out.add(AddReaction(id=out.next_id(), comment_id=comment_id, content="confused"))
        out.add(PostReportComment(id=out.next_id(), issue=number, body=reply))
