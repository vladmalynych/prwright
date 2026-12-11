"""`GitHubPort` over the GitHub REST API, with GraphQL only for draft <-> ready (SPEC 7.1).

Layout:

- `RetryPolicy` decides whether a failed response is retried and for how long to wait
  (secondary rate limits and 5xx, SPEC 7.6).
- `TokenRedactor` scrubs tokens from every message this module produces (R-TOK-2/3).
- `_ApiSession` owns the `httpx.Client`: retries, error mapping and Link-header pagination.
- `GitHubRestClient` maps each port method to one endpoint and JSON to `prwright.models`.

The only merge call is `merge_pr`, used by the `ci` step with `ci.auto_merge` on; there is
no auto-merge or review-approval call (R-MERGE-1).
"""

from __future__ import annotations

import logging
import os
import re
import time
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any, cast
from urllib.parse import quote

import httpx

from prwright.errors import ConfigError, GitHubError
from prwright.github.port import CloseReason, MergeMethod, Reaction
from prwright.models import Comment, Issue, PullRequest, WorkflowRun

log = logging.getLogger(__name__)

API_VERSION = "2026-03-10"
DEFAULT_API_URL = "https://api.github.com"
PER_PAGE = 100
RUN_ACTIVE_STATUSES = frozenset({"queued", "in_progress", "waiting", "pending", "requested"})

_MARK_READY_MUTATION = """
mutation($id: ID!) {
  markPullRequestReadyForReview(input: {pullRequestId: $id}) {
    pullRequest { isDraft }
  }
}
"""

_CONVERT_TO_DRAFT_MUTATION = """
mutation($id: ID!) {
  convertPullRequestToDraft(input: {pullRequestId: $id}) {
    pullRequest { isDraft }
  }
}
"""

FAILED_JOB_CONCLUSIONS = frozenset({"failure", "timed_out"})
#: GitHub prefixes every job-log line with an ISO timestamp; the developer does not need it.
_LOG_TIMESTAMP = re.compile(r"^\d{4}-\d\d-\d\dT[\d:.]+Z ", re.MULTILINE)

JsonObject = dict[str, Any]


# --- token hygiene ------------------------------------------------------------------------


class TokenRedactor:
    """Removes tokens from text before it reaches an exception or a log line (R-TOK-2/3).

    Matches the spec's pattern, which does not assume a 40-character token, and also the
    literal token this client was built with, whatever its shape.
    """

    PATTERN = re.compile(r"gh[pousr]_[A-Za-z0-9._\-]{36,}")
    MASK = "***"

    def __init__(self, token: str) -> None:
        self._token = token

    def __call__(self, text: str) -> str:
        if self._token:
            text = text.replace(self._token, self.MASK)
        return self.PATTERN.sub(self.MASK, text)

    def __repr__(self) -> str:
        return "TokenRedactor(***)"


# --- retry policy -------------------------------------------------------------------------


@dataclass(frozen=True)
class RetryPolicy:
    """When and how long to wait before retrying a request (SPEC 7.6).

    Secondary limits (403/429): honour `retry-after`; else wait for `x-ratelimit-reset`
    when `x-ratelimit-remaining` is 0; else wait at least `secondary_floor` seconds, growing
    exponentially. 5xx and transport errors back off exponentially from `base_delay`.
    Every wait is capped at `max_delay`, and at most `max_attempts` requests are made.

    A request that is not idempotent (creating a comment, issue or PR, or a dispatch) is
    retried only when GitHub provably did not process it: a rate-limit rejection, or a
    connection that was never established. After a 5xx or a read timeout the write may
    already have happened, and repeating it would create a duplicate.
    """

    max_attempts: int = 5
    base_delay: float = 1.0
    secondary_floor: float = 60.0
    max_delay: float = 900.0

    def delay_for(
        self, response: httpx.Response, attempt: int, now: float, *, idempotent: bool = True
    ) -> float | None:
        """Seconds to wait before retrying `response`, or None if it must not be retried."""
        status = response.status_code
        if status >= 500:
            return self._backoff(self.base_delay, attempt) if idempotent else None
        if status in (403, 429) and self._is_rate_limited(response):
            return self._rate_limit_delay(response, attempt, now)
        return None

    def delay_for_transport_error(
        self, error: httpx.TransportError, attempt: int, *, idempotent: bool = True
    ) -> float | None:
        """Retry any transport error of a safe request, but a write only if it was never sent."""
        if idempotent or isinstance(error, _NOT_SENT_ERRORS):
            return self._backoff(self.base_delay, attempt)
        return None

    def _rate_limit_delay(self, response: httpx.Response, attempt: int, now: float) -> float:
        headers = response.headers
        retry_after = _parse_float(headers.get("retry-after"))
        if retry_after is not None:
            return min(max(retry_after, 0.0), self.max_delay)
        reset = _parse_float(headers.get("x-ratelimit-reset"))
        if headers.get("x-ratelimit-remaining") == "0" and reset is not None:
            return min(max(reset - now, 0.0) + 1.0, self.max_delay)
        return self._backoff(self.secondary_floor, attempt)

    def _backoff(self, base: float, attempt: int) -> float:
        return float(min(base * 2 ** (attempt - 1), self.max_delay))

    @staticmethod
    def _is_rate_limited(response: httpx.Response) -> bool:
        if response.status_code == 429:
            return True
        headers = response.headers
        if "retry-after" in headers or headers.get("x-ratelimit-remaining") == "0":
            return True
        return "rate limit" in response.text.lower()


#: Transport errors raised before the request reached GitHub: safe to retry any request.
_NOT_SENT_ERRORS = (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)


def _parse_float(value: str | None) -> float | None:
    if value is None:
        return None
    try:
        return float(value)
    except ValueError:
        return None


# --- HTTP session ---------------------------------------------------------------------------


class _ApiSession:
    """Sends requests with retries, maps failures to `GitHubError`, follows pagination."""

    def __init__(
        self,
        client: httpx.Client,
        redact: TokenRedactor,
        retry: RetryPolicy,
        sleep: Callable[[float], None],
        clock: Callable[[], float],
    ) -> None:
        self._client = client
        self._redact = redact
        self._retry = retry
        self._sleep = sleep
        self._clock = clock

    def close(self) -> None:
        self._client.close()

    def request(
        self,
        method: str,
        url: str,
        *,
        json: Any = None,
        params: Mapping[str, str | int] | None = None,
        accept: Callable[[httpx.Response], bool] | None = None,
        idempotent: bool | None = None,
        follow_redirects: bool = False,
    ) -> httpx.Response:
        """Send one logical request. Returns 2xx responses and those `accept` allows.

        `idempotent` defaults to "anything but POST"; pass True for a POST that GitHub
        treats as a set operation (labels, reactions, links). `follow_redirects` is for
        downloads that GitHub serves from another host; httpx drops the Authorization
        header when a redirect leaves the API origin.
        """
        safe = method != "POST" if idempotent is None else idempotent
        for attempt in range(1, self._retry.max_attempts + 1):
            last_attempt = attempt == self._retry.max_attempts
            try:
                response = self._client.request(
                    method, url, json=json, params=params, follow_redirects=follow_redirects
                )
            except httpx.TransportError as exc:
                reason = self._redact(f"{type(exc).__name__}: {exc}")
                wait = self._retry.delay_for_transport_error(exc, attempt, idempotent=safe)
                if wait is None or last_attempt:
                    raise GitHubError(self._describe(method, url, reason)) from None
                self._wait(wait, method, url, reason)
                continue

            if response.is_success or (accept is not None and accept(response)):
                return response
            delay = self._retry.delay_for(response, attempt, self._clock(), idempotent=safe)
            if delay is None or last_attempt:
                raise GitHubError(self._failure(method, url, response))
            self._wait(delay, method, url, f"HTTP {response.status_code}")
        raise AssertionError("unreachable: the retry loop always returns or raises")

    def get_json(self, url: str, params: Mapping[str, str | int] | None = None) -> Any:
        return self.request("GET", url, params=params).json()

    def paginate(self, url: str, params: Mapping[str, str | int] | None = None) -> Iterator[Any]:
        """Yield every item of a list endpoint, following `Link: rel="next"` (SPEC 3.5)."""
        next_url: str | None = url
        next_params: Mapping[str, str | int] | None = {**(params or {}), "per_page": PER_PAGE}
        while next_url is not None:
            response = self.request("GET", next_url, params=next_params)
            yield from response.json()
            next_url = response.links.get("next", {}).get("url")
            next_params = None  # the next link already carries the query string

    def _wait(self, delay: float, method: str, url: str, reason: str) -> None:
        log.warning("GitHub %s %s: %s, retrying in %.1fs", method, self._path(url), reason, delay)
        self._sleep(delay)

    def _failure(self, method: str, url: str, response: httpx.Response) -> str:
        detail = _error_message(response)
        reason = f"HTTP {response.status_code}" + (f": {detail}" if detail else "")
        return self._describe(method, url, reason)

    def _describe(self, method: str, url: str, reason: str) -> str:
        return self._redact(f"GitHub {method} {self._path(url)} failed: {reason}")

    @staticmethod
    def _path(url: str) -> str:
        return httpx.URL(url).path or url


def _error_message(response: httpx.Response, limit: int = 300) -> str:
    try:
        body = response.json()
    except ValueError:
        return response.text[:limit]
    if isinstance(body, dict) and isinstance(body.get("message"), str):
        return cast(str, body["message"])[:limit]
    return response.text[:limit]


def _already_exists(response: httpx.Response) -> bool:
    """GitHub answers 422 "already exists" for an idempotent re-add (SPEC 7.1)."""
    text = response.text.lower()
    return response.status_code == 422 and ("already exists" in text or "already_exists" in text)


def _not_found(response: httpx.Response) -> bool:
    return response.status_code == 404


# --- JSON -> models ----------------------------------------------------------------------


def _datetime(value: Any) -> datetime | None:
    return datetime.fromisoformat(value) if isinstance(value, str) else None


def _label_names(data: JsonObject) -> tuple[str, ...]:
    return tuple(label["name"] for label in data.get("labels") or [])


def _login(data: JsonObject) -> str:
    user = data.get("user") or {}
    return str(user.get("login", ""))


def issue_from_json(data: JsonObject) -> Issue:
    """Map a REST issue object to `Issue`; `type.name` becomes `type_name`."""
    issue_type = data.get("type") or {}
    return Issue(
        number=data["number"],
        id=data["id"],
        title=data.get("title") or "",
        body=data.get("body") or "",
        state=data["state"],
        author=_login(data),
        labels=_label_names(data),
        state_reason=data.get("state_reason"),
        type_name=issue_type.get("name"),
        closed_at=_datetime(data.get("closed_at")),
    )


def comment_from_json(data: JsonObject) -> Comment:
    """Map a REST issue comment to `Comment`; `user.type` becomes `author_type`."""
    created_at = _datetime(data.get("created_at"))
    if created_at is None:
        raise GitHubError(f"comment {data.get('id')} has no created_at")
    return Comment(
        id=data["id"],
        author=_login(data),
        body=data.get("body") or "",
        created_at=created_at,
        author_association=data.get("author_association") or "NONE",
        author_type=(data.get("user") or {}).get("type") or "User",
    )


def pull_request_from_json(data: JsonObject) -> PullRequest:
    """Map a REST pull request (single or list item) to `PullRequest`."""
    head, base = data["head"], data["base"]
    head_repo = (head.get("repo") or {}).get("full_name")
    base_repo = (base.get("repo") or {}).get("full_name")
    return PullRequest(
        number=data["number"],
        title=data.get("title") or "",
        head_branch=head["ref"],
        head_sha=head["sha"],
        base_branch=base["ref"],
        state=data["state"],
        draft=bool(data.get("draft")),
        merged=bool(data.get("merged") or data.get("merged_at")),
        body=data.get("body") or "",
        labels=_label_names(data),
        cross_repo=head_repo != base_repo,
    )


def workflow_run_from_json(data: JsonObject) -> WorkflowRun:
    return WorkflowRun(
        id=int(data["id"]),
        name=data.get("name") or "",
        event=data.get("event") or "",
        head_branch=data.get("head_branch") or "",
        head_sha=data.get("head_sha") or "",
        status=data.get("status") or "",
        conclusion=data.get("conclusion"),
        attempt=int(data.get("run_attempt") or 1),
        url=data.get("html_url") or "",
        title=data.get("display_title") or "",
    )


def _issues_only(items: Iterator[JsonObject]) -> list[Issue]:
    """Issue list endpoints may include PRs; those carry a `pull_request` key."""
    return [issue_from_json(item) for item in items if "pull_request" not in item]


# --- the adapter --------------------------------------------------------------------------


class GitHubRestClient:
    """`GitHubPort` backed by GitHub's REST API (SPEC 3.5, 7.1).

    `transport` lets tests inject `httpx.MockTransport`; `sleep` and `clock` make retry
    waits observable and instant. The token lives only in the client's headers and in the
    redactor; it never appears in a URL, an exception or a log line (R-TOK-3).
    """

    def __init__(
        self,
        token: str,
        repo: str,
        api_url: str = DEFAULT_API_URL,
        graphql_url: str | None = None,
        *,
        transport: httpx.BaseTransport | None = None,
        retry: RetryPolicy | None = None,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.time,
        timeout: float = 30.0,
    ) -> None:
        owner, _, name = repo.partition("/")
        if not owner or not name or "/" in name:
            raise ConfigError(f"repository must be 'owner/name', got {repo!r}")
        self._owner = owner
        self._repo_path = f"/repos/{owner}/{name}"
        api_url = api_url.rstrip("/")
        self._graphql_url = graphql_url or f"{api_url}/graphql"
        client = httpx.Client(
            base_url=api_url,
            transport=transport,
            timeout=timeout,
            headers={
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": API_VERSION,
                "Authorization": f"Bearer {token}",
                "User-Agent": "prwright",
            },
        )
        self._api = _ApiSession(client, TokenRedactor(token), retry or RetryPolicy(), sleep, clock)

    def __repr__(self) -> str:
        return f"GitHubRestClient(repo={self._repo_path.removeprefix('/repos/')!r})"

    def close(self) -> None:
        self._api.close()

    def __enter__(self) -> GitHubRestClient:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    # --- reads ---------------------------------------------------------------------------

    def get_issue(self, n: int) -> Issue:
        return issue_from_json(self._api.get_json(self._url(f"issues/{n}")))

    def list_comments(self, n: int) -> list[Comment]:
        return [comment_from_json(c) for c in self._api.paginate(self._url(f"issues/{n}/comments"))]

    def get_comment(self, comment_id: int) -> Comment | None:
        """One comment by id; None when it was deleted (404)."""
        url = self._url(f"issues/comments/{comment_id}")
        response = self._api.request("GET", url, accept=_not_found)
        return None if response.status_code == 404 else comment_from_json(response.json())

    def get_parent(self, n: int) -> Issue | None:
        """404 means "no parent"; trust the status, not the body (SPEC 7.1)."""
        response = self._api.request("GET", self._url(f"issues/{n}/parent"), accept=_not_found)
        if response.status_code == 404:
            return None
        return issue_from_json(response.json())

    def list_sub_issues(self, n: int) -> list[Issue]:
        return _issues_only(self._api.paginate(self._url(f"issues/{n}/sub_issues")))

    def list_blocked_by(self, n: int) -> list[Issue]:
        url = self._url(f"issues/{n}/dependencies/blocked_by")
        return _issues_only(self._api.paginate(url))

    def find_pr_by_head(self, branch: str) -> PullRequest | None:
        """Most recent PR (any state) whose head is `owner:branch`."""
        params = {"head": f"{self._owner}:{branch}", "state": "all"}
        for item in self._api.paginate(self._url("pulls"), params):
            return pull_request_from_json(item)
        return None

    def get_pr(self, n: int) -> PullRequest:
        return pull_request_from_json(self._api.get_json(self._url(f"pulls/{n}")))

    def get_default_branch_sha(self) -> str:
        branch = self._api.get_json(self._repo_path)["default_branch"]
        data = self._api.get_json(self._url(f"branches/{quote(branch, safe='')}"))
        return str(data["commit"]["sha"])

    def run_in_progress(self, run_id: int) -> bool:
        status = self._api.get_json(self._url(f"actions/runs/{run_id}")).get("status")
        return status in RUN_ACTIVE_STATUSES

    def list_active_runs(self, workflow: str) -> list[WorkflowRun]:
        """Queued, waiting or running runs of `workflow` (a file name) among its latest 100."""
        data = self._api.get_json(
            self._url(f"actions/workflows/{workflow}/runs"), {"per_page": 100}
        )
        runs = [workflow_run_from_json(item) for item in data.get("workflow_runs", [])]
        return [run for run in runs if run.status in RUN_ACTIVE_STATUSES]

    def list_open_issues(self) -> list[Issue]:
        """Open issues of the repository, excluding pull requests (used by reconcile)."""
        return _issues_only(self._api.paginate(self._url("issues"), {"state": "open"}))

    def get_run(self, run_id: int) -> WorkflowRun:
        return workflow_run_from_json(self._api.get_json(self._url(f"actions/runs/{run_id}")))

    def failed_job_logs(self, run_id: int, tail_lines: int) -> list[tuple[str, str]]:
        """(job name, last `tail_lines` log lines) of each failed job of the latest attempt."""
        data = self._api.get_json(
            self._url(f"actions/runs/{run_id}/jobs"), {"filter": "latest", "per_page": PER_PAGE}
        )
        logs = []
        for job in data.get("jobs") or []:
            if job.get("conclusion") not in FAILED_JOB_CONCLUSIONS:
                continue
            url = self._url(f"actions/jobs/{job['id']}/logs")
            text = self._api.request("GET", url, follow_redirects=True).text
            lines = _LOG_TIMESTAMP.sub("", text).splitlines()[-tail_lines:]
            logs.append((str(job.get("name") or job["id"]), "\n".join(lines)))
        return logs

    # --- writes --------------------------------------------------------------------------

    def create_comment(self, n: int, body: str) -> int:
        response = self._api.request("POST", self._url(f"issues/{n}/comments"), json={"body": body})
        return int(response.json()["id"])

    def update_comment(self, comment_id: int, body: str) -> None:
        url = self._url(f"issues/comments/{comment_id}")
        self._api.request("PATCH", url, json={"body": body})

    def add_reaction(self, comment_id: int, content: Reaction) -> None:
        url = self._url(f"issues/comments/{comment_id}/reactions")
        self._api.request("POST", url, json={"content": content}, idempotent=True)

    def add_labels(self, n: int, labels: list[str]) -> None:
        """POST adds to the set; never PATCH `labels`, which replaces it (SPEC 7.1)."""
        url = self._url(f"issues/{n}/labels")
        self._api.request("POST", url, json={"labels": labels}, idempotent=True)

    def remove_label(self, n: int, label: str) -> None:
        """Removing a label the issue does not carry (404) is a no-op."""
        url = self._url(f"issues/{n}/labels/{quote(label, safe='')}")
        self._api.request("DELETE", url, accept=_not_found)

    def create_label(self, name: str, color: str) -> None:
        payload = {"name": name, "color": color.removeprefix("#")}
        url = self._url("labels")
        self._api.request("POST", url, json=payload, accept=_already_exists, idempotent=True)

    def create_issue(self, title: str, body: str, type_name: str | None) -> Issue:
        payload: JsonObject = {"title": title, "body": body}
        if type_name is not None:
            payload["type"] = type_name
        response = self._api.request("POST", self._url("issues"), json=payload)
        return issue_from_json(response.json())

    def update_issue_body(self, n: int, body: str) -> None:
        self._api.request("PATCH", self._url(f"issues/{n}"), json={"body": body})

    def close_issue(self, n: int, reason: CloseReason) -> None:
        payload = {"state": "closed", "state_reason": reason}
        self._api.request("PATCH", self._url(f"issues/{n}"), json=payload)

    def add_sub_issue(self, parent: int, child_id: int) -> None:
        """`child_id` is the numeric issue id; an existing link counts as success."""
        url = self._url(f"issues/{parent}/sub_issues")
        payload = {"sub_issue_id": child_id}
        self._api.request("POST", url, json=payload, accept=_already_exists, idempotent=True)

    def add_blocked_by(self, n: int, blocker_id: int) -> None:
        """Mark issue `n` as blocked by the issue with numeric id `blocker_id`."""
        url = self._url(f"issues/{n}/dependencies/blocked_by")
        payload = {"issue_id": blocker_id}
        self._api.request("POST", url, json=payload, accept=_already_exists, idempotent=True)

    def create_pr(self, title: str, head: str, base: str, body: str, draft: bool) -> PullRequest:
        payload = {"title": title, "head": head, "base": base, "body": body, "draft": draft}
        response = self._api.request("POST", self._url("pulls"), json=payload)
        return pull_request_from_json(response.json())

    def update_pr_body(self, n: int, body: str) -> None:
        self._api.request("PATCH", self._url(f"pulls/{n}"), json={"body": body})

    def mark_ready_for_review(self, n: int) -> None:
        """REST cannot flip draft -> ready, so this uses GraphQL with the PR's node id."""
        node_id = self._api.get_json(self._url(f"pulls/{n}"))["node_id"]
        self._graphql(_MARK_READY_MUTATION, {"id": node_id})

    def convert_to_draft(self, n: int) -> None:
        """REST cannot flip ready -> draft either; GraphQL with the PR's node id."""
        node_id = self._api.get_json(self._url(f"pulls/{n}"))["node_id"]
        self._graphql(_CONVERT_TO_DRAFT_MUTATION, {"id": node_id})

    def merge_pr(self, n: int, head_sha: str, method: MergeMethod) -> None:
        """Merge only if the head is still `head_sha` (GitHub answers 409 otherwise).

        Never retried after a server error: the merge may already have happened.
        """
        payload = {"sha": head_sha, "merge_method": method}
        self._api.request("PUT", self._url(f"pulls/{n}/merge"), json=payload, idempotent=False)

    def delete_branch(self, branch: str) -> None:
        """A branch that is already gone (404, or 422 "Reference does not exist") is fine."""
        url = self._url(f"git/refs/heads/{quote(branch, safe='/')}")
        self._api.request("DELETE", url, accept=lambda r: r.status_code in (404, 422))

    def rerun_failed_jobs(self, run_id: int) -> None:
        self._api.request("POST", self._url(f"actions/runs/{run_id}/rerun-failed-jobs"))

    def dispatch(self, workflow: str, ref: str, inputs: dict[str, str]) -> None:
        url = self._url(f"actions/workflows/{quote(workflow, safe='')}/dispatches")
        self._api.request("POST", url, json={"ref": ref, "inputs": inputs})

    # --- helpers -------------------------------------------------------------------------

    def _url(self, suffix: str) -> str:
        return f"{self._repo_path}/{suffix}"

    def _graphql(self, query: str, variables: JsonObject) -> JsonObject:
        """Only used to flip a PR between draft and ready, which is safe to repeat."""
        payload = {"query": query, "variables": variables}
        response = self._api.request("POST", self._graphql_url, json=payload, idempotent=True)
        body = cast(JsonObject, response.json())
        errors = body.get("errors")
        if errors:
            messages = "; ".join(str(e.get("message", e)) for e in errors)
            raise GitHubError(f"GitHub GraphQL request failed: {messages[:300]}")
        return cast(JsonObject, body.get("data") or {})


def client_from_env(repo: str | None = None) -> GitHubRestClient:
    """Build a client from the environment (R-TOK-3: the token is read, never passed in argv).

    The token comes from `AIB_GITHUB_TOKEN`, falling back to `GITHUB_TOKEN`; the repository
    from `repo` or `GITHUB_REPOSITORY`.
    """
    token = os.environ.get("AIB_GITHUB_TOKEN") or os.environ.get("GITHUB_TOKEN")
    if not token:
        raise ConfigError("no GitHub token: set AIB_GITHUB_TOKEN or GITHUB_TOKEN")
    repo = repo or os.environ.get("GITHUB_REPOSITORY")
    if not repo:
        raise ConfigError("no repository: pass one or set GITHUB_REPOSITORY")
    api_url = os.environ.get("GITHUB_API_URL") or DEFAULT_API_URL
    return GitHubRestClient(token, repo, api_url)
