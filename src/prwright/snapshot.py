"""A frozen, read-only view of everything advance needs to decide (README 3.2, 6.3)."""

from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import datetime

from prwright.config import Config
from prwright.github.port import GitHubPort
from prwright.models import Issue, PullRequest
from prwright.state import BotState, Role
from prwright.status import StatusStore


@dataclass(frozen=True)
class SliceFacts:
    issue: Issue
    state: BotState | None
    open_pr: PullRequest | None
    open_blockers: tuple[int, ...]
    last_blocker_closed_at: datetime | None

    @property
    def run_active(self) -> bool:
        return (
            self.state is not None and self.state.run is not None and self.state.run.result is None
        )


@dataclass(frozen=True)
class IssueSnapshot:
    issue: Issue
    state: BotState
    kill_switch_on: bool
    stop_label_set: bool
    open_pr: PullRequest | None = None  # for a single issue
    slices: tuple[SliceFacts, ...] = ()  # for a parent, in sub-issue order

    @property
    def is_parent(self) -> bool:
        return self.state.role == Role.PARENT

    @property
    def run_active(self) -> bool:
        return self.state.run is not None and self.state.run.result is None


class SnapshotBuilder:
    """Reads GitHub once and freezes the result."""

    def __init__(self, github: GitHubPort, store: StatusStore, config: Config) -> None:
        self._github = github
        self._store = store
        self._config = config

    def build(self, target: int) -> IssueSnapshot:
        issue = self._github.get_issue(target)
        loaded = self._store.load(target, default=BotState(issue=target, role=Role.SINGLE))
        assert loaded is not None
        state = loaded.state
        slices: tuple[SliceFacts, ...] = ()
        open_pr = None
        if state.role == Role.PARENT:
            slices = tuple(self._slice_facts(s) for s in self._github.list_sub_issues(target))
        else:
            open_pr = self._open_pr(target)
        return IssueSnapshot(
            issue=issue,
            state=state,
            kill_switch_on=self.kill_switch_on(),
            stop_label_set=issue.has_label(self._config.security.stop_label),
            open_pr=open_pr,
            slices=slices,
        )

    def kill_switch_on(self) -> bool:
        """True only while the bot is explicitly enabled; unset means off (README 8.10)."""
        return os.environ.get(self._config.security.kill_switch_var, "").lower() == "true"

    def _open_pr(self, issue: int) -> PullRequest | None:
        pr = self._github.find_pr_by_head(f"{self._config.publish.branch_prefix}{issue}")
        return pr if pr is not None and pr.is_open else None

    def _slice_facts(self, issue: Issue) -> SliceFacts:
        loaded = self._store.load(issue.number)
        # Re-read every blocker rather than trusting the summary counts (README 6.3).
        blockers = [
            self._github.get_issue(b.number) for b in self._github.list_blocked_by(issue.number)
        ]
        closed_times = [b.closed_at for b in blockers if b.closed_at is not None]
        return SliceFacts(
            issue=issue,
            state=loaded.state if loaded else None,
            open_pr=self._open_pr(issue.number) if issue.is_open else None,
            open_blockers=tuple(b.number for b in blockers if b.is_open),
            last_blocker_closed_at=max(closed_times, default=None),
        )
