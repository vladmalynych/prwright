"""In-memory `GitHubPort` for tests (SPEC 3.5).

`FakeGitHub` behaves like the REST adapter where tests can observe it: issues and PRs share
one number sequence, sub-issue and dependency links take numeric ids, re-adding a link is
idempotent, and unknown numbers raise `GitHubError`. Like the port, its only merge is
`merge_pr`, which refuses a moved head, and it has no auto-merge or review approval.
"""

from __future__ import annotations

import itertools
import re
from collections.abc import Callable, Iterable
from dataclasses import replace
from datetime import UTC, datetime

from prwright.errors import GitHubError
from prwright.github.port import CloseReason, MergeMethod, Reaction
from prwright.github.rest import RUN_ACTIVE_STATUSES
from prwright.models import Comment, Issue, IssueState, PullRequest, WorkflowRun

DEFAULT_LABEL_COLOR = "ededed"
_CLOSES = re.compile(r"\b(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?) #(\d+)", re.IGNORECASE)

LabelUpdate = Callable[[tuple[str, ...]], tuple[str, ...]]


class FakeGitHub:
    """A complete, deterministic in-memory GitHub repository.

    Public attributes are the recorded state, for assertions:
    `issues`, `prs`, `comments` (comment id -> (issue number, Comment)), `repo_labels`
    (name -> color), `sub_issues` (parent number -> child numbers), `blocked_by`
    (issue number -> blocker numbers), `runs` (run id -> status), `dispatches`
    ((workflow, inputs) in call order), `reactions` ((comment id, content)),
    `workflow_runs` and `job_logs` (run id -> [(job, log)]), and the CI writes `merges`
    ((pr, sha, method)), `deleted_branches` and `reruns` (run ids).
    """

    def __init__(
        self,
        *,
        owner: str = "owner",
        bot_login: str = "prwright[bot]",
        default_branch_sha: str = "0" * 40,
    ) -> None:
        self.owner = owner
        self.bot_login = bot_login
        self.default_branch_sha = default_branch_sha

        self.issues: dict[int, Issue] = {}
        self.prs: dict[int, PullRequest] = {}
        self.comments: dict[int, tuple[int, Comment]] = {}
        self.repo_labels: dict[str, str] = {}
        self.sub_issues: dict[int, list[int]] = {}
        self.blocked_by: dict[int, list[int]] = {}
        self.runs: dict[int, str] = {}
        self.dispatches: list[tuple[str, dict[str, str]]] = []
        self.reactions: list[tuple[int, Reaction]] = []
        self.workflow_runs: dict[int, WorkflowRun] = {}
        #: workflow file -> its queued or running runs, for `list_active_runs`.
        self.active_runs: dict[str, list[WorkflowRun]] = {}
        self.job_logs: dict[int, list[tuple[str, str]]] = {}
        self.merges: list[tuple[int, str, MergeMethod]] = []
        self.deleted_branches: list[str] = []
        self.reruns: list[int] = []

        self._numbers = itertools.count(1)  # issues and PRs share numbers, as on GitHub
        self._issue_ids = itertools.count(1001)
        self._comment_ids = itertools.count(5001)
        self._shas = itertools.count(1)

    # --- test helpers --------------------------------------------------------------------

    def seed_issue(
        self,
        title: str = "Issue",
        body: str = "",
        *,
        author: str = "owner",
        labels: Iterable[str] = (),
        type_name: str | None = None,
        state: IssueState = "open",
    ) -> Issue:
        """Create an issue as a human would, bypassing the bot's write path."""
        issue = Issue(
            number=next(self._numbers),
            id=next(self._issue_ids),
            title=title,
            body=body,
            state=state,
            author=author,
            labels=tuple(labels),
            type_name=type_name,
            state_reason="completed" if state == "closed" else None,
            closed_at=_now() if state == "closed" else None,
        )
        self.issues[issue.number] = issue
        return issue

    def seed_comment(
        self,
        n: int,
        body: str,
        *,
        author: str = "owner",
        author_association: str = "OWNER",
        author_type: str = "User",
        created_at: datetime | None = None,
    ) -> Comment:
        """Add a comment to issue or PR `n` (a human one by default)."""
        self._require_thread(n)
        comment = Comment(
            id=next(self._comment_ids),
            author=author,
            body=body,
            created_at=created_at or _now(),
            author_association=author_association,
            author_type=author_type,
        )
        self.comments[comment.id] = (n, comment)
        return comment

    def close(self, n: int, reason: CloseReason = "completed") -> Issue:
        """Close issue `n` as its owner would, e.g. to trigger the `issues.closed` path."""
        issue = replace(self._issue(n), state="closed", state_reason=reason, closed_at=_now())
        self.issues[n] = issue
        return issue

    def seed_pr(
        self,
        head_branch: str,
        *,
        title: str = "PR",
        body: str = "",
        base_branch: str = "master",
        draft: bool = True,
        state: IssueState = "open",
        merged: bool = False,
        head_sha: str | None = None,
        labels: Iterable[str] = (),
        cross_repo: bool = False,
    ) -> PullRequest:
        """Create a pull request directly, without the open-PR uniqueness check."""
        pr = PullRequest(
            number=next(self._numbers),
            title=title,
            head_branch=head_branch,
            head_sha=head_sha or self._next_sha(),
            base_branch=base_branch,
            state=state,
            draft=draft,
            merged=merged,
            body=body,
            labels=tuple(labels),
            cross_repo=cross_repo,
        )
        self.prs[pr.number] = pr
        return pr

    def seed_run(self, run_id: int, status: str) -> None:
        """Record a workflow run with a REST `status` such as "in_progress" or "completed"."""
        self.runs[run_id] = status

    def seed_workflow_run(self, run: WorkflowRun, logs: Iterable[tuple[str, str]] = ()) -> None:
        """Record a full workflow run and the logs of its failed jobs."""
        self.workflow_runs[run.id] = run
        self.runs[run.id] = run.status
        self.job_logs[run.id] = list(logs)

    def comments_on(self, n: int) -> list[Comment]:
        """Comments on issue or PR `n`, oldest first."""
        return [c for number, c in self.comments.values() if number == n]

    # --- reads ---------------------------------------------------------------------------

    def get_issue(self, n: int) -> Issue:
        return self._issue(n)

    def list_comments(self, n: int) -> list[Comment]:
        self._require_thread(n)
        return self.comments_on(n)

    def get_comment(self, comment_id: int) -> Comment | None:
        entry = self.comments.get(comment_id)
        return entry[1] if entry is not None else None

    def get_parent(self, n: int) -> Issue | None:
        self._issue(n)
        for parent, children in self.sub_issues.items():
            if n in children:
                return self.issues[parent]
        return None

    def list_sub_issues(self, n: int) -> list[Issue]:
        self._issue(n)
        return [self.issues[c] for c in self.sub_issues.get(n, [])]

    def list_blocked_by(self, n: int) -> list[Issue]:
        self._issue(n)
        return [self.issues[b] for b in self.blocked_by.get(n, [])]

    def find_pr_by_head(self, branch: str) -> PullRequest | None:
        matches = [pr for pr in self.prs.values() if pr.head_branch == branch]
        return max(matches, key=lambda pr: pr.number, default=None)

    def get_pr(self, n: int) -> PullRequest:
        return self._pr(n)

    def get_default_branch_sha(self) -> str:
        return self.default_branch_sha

    def list_active_runs(self, workflow: str) -> list[WorkflowRun]:
        return [r for r in self.active_runs.get(workflow, []) if r.status in RUN_ACTIVE_STATUSES]

    def run_in_progress(self, run_id: int) -> bool:
        if run_id not in self.runs:
            raise GitHubError(f"workflow run {run_id} not found")
        return self.runs[run_id] in RUN_ACTIVE_STATUSES

    def list_open_issues(self) -> list[Issue]:
        return [issue for issue in self.issues.values() if issue.is_open]

    def get_run(self, run_id: int) -> WorkflowRun:
        if run_id not in self.workflow_runs:
            raise GitHubError(f"workflow run {run_id} not found")
        return self.workflow_runs[run_id]

    def failed_job_logs(self, run_id: int, tail_lines: int) -> list[tuple[str, str]]:
        self.get_run(run_id)
        return [
            (job, "\n".join(log.splitlines()[-tail_lines:]))
            for job, log in self.job_logs.get(run_id, [])
        ]

    # --- writes --------------------------------------------------------------------------

    def create_comment(self, n: int, body: str) -> int:
        comment = self.seed_comment(
            n, body, author=self.bot_login, author_association="NONE", author_type="Bot"
        )
        return comment.id

    def update_comment(self, comment_id: int, body: str) -> None:
        if comment_id not in self.comments:
            raise GitHubError(f"comment {comment_id} not found")
        n, comment = self.comments[comment_id]
        self.comments[comment_id] = (n, replace(comment, body=body))

    def add_reaction(self, comment_id: int, content: Reaction) -> None:
        if comment_id not in self.comments:
            raise GitHubError(f"comment {comment_id} not found")
        if (comment_id, content) not in self.reactions:
            self.reactions.append((comment_id, content))

    def add_labels(self, n: int, labels: list[str]) -> None:
        for name in labels:
            self.repo_labels.setdefault(name, DEFAULT_LABEL_COLOR)
        self._set_labels(n, lambda current: current + tuple(x for x in labels if x not in current))

    def remove_label(self, n: int, label: str) -> None:
        self._set_labels(n, lambda current: tuple(x for x in current if x != label))

    def create_label(self, name: str, color: str) -> None:
        self.repo_labels.setdefault(name, color.removeprefix("#"))

    def create_issue(self, title: str, body: str, type_name: str | None) -> Issue:
        return self.seed_issue(title, body, author=self.bot_login, type_name=type_name)

    def update_issue_body(self, n: int, body: str) -> None:
        self.issues[n] = replace(self._issue(n), body=body)

    def close_issue(self, n: int, reason: CloseReason) -> None:
        self.close(n, reason)

    def add_sub_issue(self, parent: int, child_id: int) -> None:
        self._issue(parent)
        child = self._number_for_id(child_id)
        current = self.get_parent(child)
        if current is not None and current.number != parent:
            raise GitHubError(f"issue #{child} already has parent #{current.number}")
        children = self.sub_issues.setdefault(parent, [])
        if child not in children:
            children.append(child)

    def add_blocked_by(self, n: int, blocker_id: int) -> None:
        self._issue(n)
        blocker = self._number_for_id(blocker_id)
        blockers = self.blocked_by.setdefault(n, [])
        if blocker not in blockers:
            blockers.append(blocker)

    def create_pr(self, title: str, head: str, base: str, body: str, draft: bool) -> PullRequest:
        existing = self.find_pr_by_head(head)
        if existing is not None and existing.is_open:
            raise GitHubError(f"a pull request already exists for {self.owner}:{head}")
        return self.seed_pr(head, title=title, body=body, base_branch=base, draft=draft)

    def update_pr_body(self, n: int, body: str) -> None:
        self.prs[n] = replace(self._pr(n), body=body)

    def mark_ready_for_review(self, n: int) -> None:
        self.prs[n] = replace(self._pr(n), draft=False)

    def convert_to_draft(self, n: int) -> None:
        self.prs[n] = replace(self._pr(n), draft=True)

    def merge_pr(self, n: int, head_sha: str, method: MergeMethod) -> None:
        """Like GitHub: 409 when the head moved, 405 when it is not open; closes `Closes #N`."""
        pr = self._pr(n)
        if not pr.is_open or pr.draft:
            raise GitHubError(f"pull request #{n} is not mergeable (HTTP 405)")
        if pr.head_sha != head_sha:
            raise GitHubError(f"head of #{n} was modified (HTTP 409)")
        self.prs[n] = replace(pr, state="closed", merged=True)
        self.merges.append((n, head_sha, method))
        for match in _CLOSES.finditer(pr.body):
            closes = int(match.group(1))
            if closes in self.issues and self.issues[closes].is_open:
                self.close(closes, "completed")

    def delete_branch(self, branch: str) -> None:
        self.deleted_branches.append(branch)

    def rerun_failed_jobs(self, run_id: int) -> None:
        self.get_run(run_id)
        self.reruns.append(run_id)

    def dispatch(self, workflow: str, ref: str, inputs: dict[str, str]) -> None:
        self.dispatches.append((workflow, dict(inputs)))

    # --- internals -----------------------------------------------------------------------

    def _issue(self, n: int) -> Issue:
        if n not in self.issues:
            raise GitHubError(f"issue #{n} not found")
        return self.issues[n]

    def _pr(self, n: int) -> PullRequest:
        if n not in self.prs:
            raise GitHubError(f"pull request #{n} not found")
        return self.prs[n]

    def _require_thread(self, n: int) -> None:
        if n not in self.issues and n not in self.prs:
            raise GitHubError(f"issue or pull request #{n} not found")

    def _number_for_id(self, issue_id: int) -> int:
        for issue in self.issues.values():
            if issue.id == issue_id:
                return issue.number
        raise GitHubError(f"issue with id {issue_id} not found")

    def _set_labels(self, n: int, update: LabelUpdate) -> None:
        """Labels live on issues and on PRs (a PR is an issue on GitHub)."""
        if n in self.prs:
            pr = self.prs[n]
            self.prs[n] = replace(pr, labels=update(pr.labels))
        else:
            issue = self._issue(n)
            self.issues[n] = replace(issue, labels=update(issue.labels))

    def _next_sha(self) -> str:
        return f"{next(self._shas):040x}"


def _now() -> datetime:
    return datetime.now(UTC)
