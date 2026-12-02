"""Reading and writing the bot's status comment (README 4.2, R-STATE-1..4)."""

from __future__ import annotations

import logging
from dataclasses import dataclass

from prwright.errors import GitHubError
from prwright.github.port import GitHubPort
from prwright.markers import STATUS_MARKER
from prwright.models import Comment
from prwright.state import BotState, Phase, StateCodec

log = logging.getLogger("prwright.status")

_PHASE_TEXT: dict[Phase, str] = {
    Phase.NEW: "new",
    Phase.PLANNING: "planning",
    Phase.PLANNED: "planned",
    Phase.WAITING_APPROVAL: "waiting for /ai-implement",
    Phase.QUEUED: "queued",
    Phase.IMPLEMENTING: "implementing",
    Phase.PR_OPEN: "PR open",
    Phase.MERGED: "merged",
    Phase.ADVANCING: "advancing",
    Phase.VALIDATING: "validating",
    Phase.DONE: "done",
    Phase.HALTED: "halted",
    Phase.STOPPED: "stopped (kill switch)",
}


@dataclass(frozen=True)
class LoadedState:
    state: BotState
    comment_id: int | None  # None: no status comment exists yet


class StatusRenderer:
    """Renders the human-readable part of a status comment plus the hidden state block."""

    def render(self, state: BotState, status_line: str = "") -> str:
        line = status_line or self._default_line(state)
        rows = [
            ("Role", state.role.value),
            ("Approved", f"by @{state.approved.by}" if state.approved else "—"),
            ("Parent", f"#{state.parent}" if state.parent else "—"),
            ("Brief", f"`{state.brief.status}`" if state.brief else "—"),
            ("PR", f"#{state.pr.number}" if state.pr else "—"),
        ]
        table = "\n".join(f"| {key} | {value} |" for key, value in rows)
        counts = state.sanitizer
        return (
            f"{STATUS_MARKER}\n"
            f"**prwright** · {line}\n\n"
            f"| | |\n|---|---|\n{table}\n\n"
            f"<sub>Inputs sanitised: {counts.html_comments} hidden HTML comments, "
            f"{counts.invisible_chars} invisible characters removed.</sub>\n"
            f"{StateCodec.encode(state)}"
        )

    @staticmethod
    def _default_line(state: BotState) -> str:
        if state.halted is not None:
            return (
                f"halted: {state.halted.reason.value} — {state.halted.detail}. "
                "Resume with /ai-implement."
            )
        return f"`{_PHASE_TEXT[state.phase]}`"


class StatusStore:
    """Finds, decodes and writes the single status comment of an issue.

    The first load of an issue scans its comments (R-STATE-3); the comment id is then
    remembered, so later loads and the read-before-write of `save` fetch one comment
    instead of paginating the whole thread.
    """

    def __init__(self, github: GitHubPort, bot_login: str) -> None:
        self._github = github
        self._bot_login = bot_login
        self._renderer = StatusRenderer()
        self._comment_ids: dict[int, int] = {}  # issue -> status comment id

    def find_comment(self, comments: list[Comment]) -> Comment | None:
        """The bot-authored status comment with the highest id (R-STATE-3)."""
        candidates = [c for c in comments if self._is_status_comment(c)]
        if len(candidates) > 1:
            log.warning("found %d status comments; using the newest", len(candidates))
        return max(candidates, key=lambda c: c.id, default=None)

    def load(self, issue: int, default: BotState | None = None) -> LoadedState | None:
        """Load the state of `issue`. Returns `default` wrapped if there is no comment yet."""
        comment = self._comment(issue)
        if comment is None:
            return LoadedState(default, None) if default is not None else None
        state = StateCodec.decode(comment.body)
        state.status_comment_id = comment.id
        return LoadedState(state, comment.id)

    def save(
        self, state: BotState, expected_revision: int | None = None, status_line: str = ""
    ) -> int:
        """Read-modify-write with a revision check (R-STATE-4). Returns the comment id."""
        current = self.load(state.issue)
        if (
            current is not None
            and expected_revision is not None
            and current.state.revision != expected_revision
        ):
            raise GitHubError(
                f"state of #{state.issue} changed concurrently "
                f"(revision {current.state.revision}, expected {expected_revision})"
            )
        state.revision += 1
        if current is not None and current.comment_id is not None:
            state.status_comment_id = current.comment_id
            self._github.update_comment(
                current.comment_id, self._renderer.render(state, status_line)
            )
            return current.comment_id
        comment_id = self._github.create_comment(
            state.issue, self._renderer.render(state, status_line)
        )
        state.status_comment_id = comment_id
        self._comment_ids[state.issue] = comment_id
        return comment_id

    # --- lookup -----------------------------------------------------------------------

    def _comment(self, issue: int) -> Comment | None:
        """The remembered comment if it is still valid, else a full scan."""
        cached_id = self._comment_ids.get(issue)
        if cached_id is not None:
            comment = self._github.get_comment(cached_id)
            if comment is not None and self._is_status_comment(comment):
                return comment
            del self._comment_ids[issue]  # deleted or rewritten: fall back to a scan
        comment = self.find_comment(self._github.list_comments(issue))
        if comment is not None:
            self._comment_ids[issue] = comment.id
        return comment

    def _is_status_comment(self, comment: Comment) -> bool:
        return comment.author == self._bot_login and StateCodec.is_status_comment(comment.body)
