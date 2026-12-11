"""Plain domain objects read from GitHub. They carry data only, no I/O."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Literal

IssueState = Literal["open", "closed"]
StateReason = Literal["completed", "not_planned", "reopened", "duplicate"]


@dataclass(frozen=True)
class Issue:
    number: int
    id: int  # numeric id, needed by the sub-issue and dependency endpoints
    title: str
    body: str
    state: IssueState
    author: str
    labels: tuple[str, ...] = ()
    state_reason: StateReason | None = None
    type_name: str | None = None
    closed_at: datetime | None = None

    @property
    def is_open(self) -> bool:
        return self.state == "open"

    def has_label(self, name: str) -> bool:
        return name in self.labels


@dataclass(frozen=True)
class Comment:
    id: int
    author: str
    body: str
    created_at: datetime
    author_association: str = "NONE"
    author_type: str = "User"  # "User" or "Bot"


@dataclass(frozen=True)
class WorkflowRun:
    """One GitHub Actions workflow run, as the `ci` step and CI fix rounds need it."""

    id: int
    name: str
    event: str
    head_branch: str
    head_sha: str
    status: str
    conclusion: str | None = None
    attempt: int = 1
    url: str = ""
    #: The run's name (`run-name:`), such as `Agent implement #95`.
    title: str = ""


@dataclass(frozen=True)
class PullRequest:
    number: int
    title: str
    head_branch: str
    head_sha: str
    base_branch: str
    state: Literal["open", "closed"]
    draft: bool
    merged: bool = False
    body: str = ""
    labels: tuple[str, ...] = field(default=())
    cross_repo: bool = False

    @property
    def is_open(self) -> bool:
        return self.state == "open"
