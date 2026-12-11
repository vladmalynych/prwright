"""GitHubRestClient against httpx.MockTransport (README 3.5, 7.1, 7.6)."""

from __future__ import annotations

import json
from collections.abc import Callable

import httpx
import pytest

from prwright.errors import GitHubError
from prwright.github.rest import GitHubRestClient, RetryPolicy, client_from_env

TOKEN = "ghs_" + "A1b2C3." * 74  # ~520 chars, like stateless installation tokens (R-TOK-2)
REPO = "octo/planner"
BASE = f"https://api.github.com/repos/{REPO}"

Handler = Callable[[httpx.Request], httpx.Response]


def make_client(handler: Handler, sleeps: list[float] | None = None) -> GitHubRestClient:
    recorded = sleeps if sleeps is not None else []
    return GitHubRestClient(
        TOKEN,
        REPO,
        transport=httpx.MockTransport(handler),
        retry=RetryPolicy(max_attempts=3),
        sleep=recorded.append,
        clock=lambda: 1_000.0,
    )


def issue_json(number: int, **extra: object) -> dict[str, object]:
    return {
        "number": number,
        "id": 9000 + number,
        "title": f"Issue {number}",
        "body": None,
        "state": "open",
        "user": {"login": "owner", "type": "User"},
        "labels": [{"name": "ai:ready"}],
        "state_reason": None,
        "type": {"name": "Task"},
        "closed_at": None,
        **extra,
    }


def comment_json(cid: int) -> dict[str, object]:
    return {
        "id": cid,
        "body": f"c{cid}",
        "user": {"login": "app[bot]", "type": "Bot"},
        "created_at": "2026-12-01T10:00:00Z",
        "author_association": "NONE",
    }


def test_sends_pinned_headers_and_maps_issue() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json=issue_json(7))

    issue = make_client(handler).get_issue(7)

    headers = seen[0].headers
    assert str(seen[0].url) == f"{BASE}/issues/7"
    assert headers["accept"] == "application/vnd.github+json"
    assert headers["x-github-api-version"] == "2026-03-10"
    assert headers["authorization"] == f"Bearer {TOKEN}"
    assert (issue.number, issue.id, issue.body, issue.type_name) == (7, 9007, "", "Task")
    assert issue.labels == ("ai:ready",)


def test_list_comments_follows_link_header_pagination() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.params.get("page") == "2":
            return httpx.Response(200, json=[comment_json(3)])
        assert request.url.params["per_page"] == "100"
        link = f'<{BASE}/issues/1/comments?per_page=100&page=2>; rel="next"'
        return httpx.Response(200, json=[comment_json(1), comment_json(2)], headers={"Link": link})

    comments = make_client(handler).list_comments(1)

    assert [c.id for c in comments] == [1, 2, 3]
    assert comments[0].author_type == "Bot"
    assert comments[0].created_at.tzinfo is not None


def test_sub_issue_list_excludes_pull_requests() -> None:
    items = [issue_json(2), issue_json(3, pull_request={"url": "x"})]
    client = make_client(lambda _: httpx.Response(200, json=items))
    assert [i.number for i in client.list_sub_issues(1)] == [2]


def test_get_parent_404_means_no_parent() -> None:
    client = make_client(lambda _: httpx.Response(404, json={"message": "Not Found"}))
    assert client.get_parent(5) is None


def test_get_parent_returns_issue() -> None:
    client = make_client(lambda _: httpx.Response(200, json=issue_json(1)))
    parent = client.get_parent(5)
    assert parent is not None and parent.number == 1


@pytest.mark.parametrize("method_name", ["add_sub_issue", "add_blocked_by"])
def test_422_already_exists_is_success(method_name: str) -> None:
    bodies: list[object] = []

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        return httpx.Response(422, json={"message": "Validation Failed: link already exists"})

    getattr(make_client(handler), method_name)(1, 9002)
    assert bodies[0] in ({"sub_issue_id": 9002}, {"issue_id": 9002})


def test_other_422_raises() -> None:
    client = make_client(lambda _: httpx.Response(422, json={"message": "Validation Failed"}))
    with pytest.raises(GitHubError, match="422"):
        client.add_sub_issue(1, 9002)


def test_secondary_limit_retries_after_retry_after() -> None:
    sleeps: list[float] = []
    responses = iter(
        [
            httpx.Response(403, headers={"retry-after": "7"}, json={"message": "secondary"}),
            httpx.Response(201, json={"id": 42}),
        ]
    )
    client = make_client(lambda _: next(responses), sleeps)

    assert client.create_comment(1, "hello") == 42
    assert sleeps == [7.0]


def test_primary_limit_waits_for_reset() -> None:
    sleeps: list[float] = []
    limited = {"x-ratelimit-remaining": "0", "x-ratelimit-reset": "1030"}
    responses = iter(
        [httpx.Response(429, headers=limited), httpx.Response(200, json=issue_json(1))]
    )
    make_client(lambda _: next(responses), sleeps).get_issue(1)
    assert sleeps == [31.0]


def test_error_after_retries_never_leaks_token() -> None:
    sleeps: list[float] = []
    echo = {"message": f"boom {TOKEN} and ghp_{'x' * 40}"}
    client = make_client(lambda _: httpx.Response(502, json=echo), sleeps)

    with pytest.raises(GitHubError) as info:
        client.get_issue(1)

    assert len(sleeps) == 2  # 3 attempts, 2 waits
    message = str(info.value)
    assert "502" in message
    assert TOKEN not in message and "ghp_" not in message and TOKEN not in repr(client)


def test_plain_403_is_not_retried() -> None:
    sleeps: list[float] = []
    client = make_client(lambda _: httpx.Response(403, json={"message": "Forbidden"}), sleeps)
    with pytest.raises(GitHubError, match="403"):
        client.get_issue(1)
    assert sleeps == []


def test_mark_ready_uses_graphql_with_node_id() -> None:
    graphql: list[dict[str, object]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/graphql":
            graphql.append(json.loads(request.content))
            return httpx.Response(200, json={"data": {"markPullRequestReadyForReview": {}}})
        assert request.url.path == f"/repos/{REPO}/pulls/12"
        return httpx.Response(200, json={"node_id": "PR_abc"})

    make_client(handler).mark_ready_for_review(12)

    assert graphql[0]["variables"] == {"id": "PR_abc"}
    assert "markPullRequestReadyForReview" in str(graphql[0]["query"])


def test_graphql_errors_raise() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/graphql":
            return httpx.Response(200, json={"errors": [{"message": "nope"}]})
        return httpx.Response(200, json={"node_id": "PR_abc"})

    with pytest.raises(GitHubError, match="nope"):
        make_client(handler).mark_ready_for_review(12)


def test_dispatch_run_status_and_default_branch_sha() -> None:
    posted: list[tuple[str, object]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "POST":
            posted.append((path, json.loads(request.content)))
            return httpx.Response(204)
        if path.endswith("/actions/runs/5"):
            return httpx.Response(200, json={"status": "in_progress"})
        if path.endswith("/actions/runs/6"):
            return httpx.Response(200, json={"status": "completed"})
        if path == f"/repos/{REPO}":
            return httpx.Response(200, json={"default_branch": "master"})
        assert path == f"/repos/{REPO}/branches/master"
        return httpx.Response(200, json={"commit": {"sha": "abc123"}})

    client = make_client(handler)
    client.dispatch("aib-implement.yml", "master", {"issue": "3"})

    assert posted == [
        (
            f"/repos/{REPO}/actions/workflows/aib-implement.yml/dispatches",
            {"ref": "master", "inputs": {"issue": "3"}},
        )
    ]
    assert client.run_in_progress(5) is True
    assert client.run_in_progress(6) is False
    assert client.get_default_branch_sha() == "abc123"


def test_find_pr_by_head_queries_owner_prefixed_head() -> None:
    pr = {
        "number": 4,
        "title": "t",
        "state": "open",
        "draft": True,
        "merged_at": None,
        "body": None,
        "labels": [],
        "head": {"ref": "agent/issue-3", "sha": "s1", "repo": {"full_name": REPO}},
        "base": {"ref": "master", "repo": {"full_name": REPO}},
    }

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.params["head"] == "octo:agent/issue-3"
        assert request.url.params["state"] == "all"
        return httpx.Response(200, json=[pr])

    found = make_client(handler).find_pr_by_head("agent/issue-3")
    assert found is not None
    assert (found.number, found.draft, found.cross_repo, found.merged) == (4, True, False, False)


def test_client_from_env_prefers_app_token(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AIB_GITHUB_TOKEN", "app")
    monkeypatch.setenv("GITHUB_TOKEN", "actions")
    monkeypatch.setenv("GITHUB_REPOSITORY", REPO)
    client = client_from_env()
    assert repr(client) == f"GitHubRestClient(repo='{REPO}')"
    client.close()


# --- idempotency-aware retries ----------------------------------------------------------------


def counting(response: httpx.Response | Exception) -> tuple[Handler, list[httpx.Request]]:
    """A handler that always answers `response` (or raises it) and records each request."""
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if isinstance(response, Exception):
            raise response
        return response

    return handler, seen


def test_create_is_not_retried_after_a_server_error() -> None:
    """A 502 may hide a comment that was created: repeating would duplicate it."""
    handler, seen = counting(httpx.Response(502, json={"message": "bad gateway"}))
    with pytest.raises(GitHubError):
        make_client(handler).create_comment(1, "hello")
    assert len(seen) == 1


def test_create_is_not_retried_after_a_read_timeout() -> None:
    handler, seen = counting(httpx.ReadTimeout("slow"))
    with pytest.raises(GitHubError):
        make_client(handler).create_issue("t", "b", "Task")
    assert len(seen) == 1


def test_create_is_retried_when_the_connection_never_opened() -> None:
    handler, seen = counting(httpx.ConnectError("refused"))
    sleeps: list[float] = []
    with pytest.raises(GitHubError):
        make_client(handler, sleeps).create_comment(1, "hello")
    assert len(seen) == 3 and sleeps == [1.0, 2.0]


def test_create_is_retried_on_a_rate_limit() -> None:
    """A rate-limit rejection means GitHub did not process the write."""
    responses = iter(
        [httpx.Response(429, headers={"retry-after": "3"}), httpx.Response(201, json={"id": 77})]
    )
    sleeps: list[float] = []
    assert make_client(lambda _: next(responses), sleeps).create_comment(1, "hi") == 77
    assert sleeps == [3.0]


def test_set_like_post_is_retried_after_a_server_error() -> None:
    """Adding labels is a set operation, so a repeat is harmless."""
    responses = iter([httpx.Response(502), httpx.Response(200, json=[])])
    make_client(lambda _: next(responses)).add_labels(1, ["plan:ready"])


def test_get_comment_returns_none_when_deleted() -> None:
    handler, _ = counting(httpx.Response(404, json={"message": "Not Found"}))
    assert make_client(handler).get_comment(5) is None
    handler, _ = counting(httpx.Response(200, json=comment_json(5)))
    comment = make_client(handler).get_comment(5)
    assert comment is not None and comment.id == 5


# --- CI: runs, logs, merge, draft, branch cleanup (README 6.8) ----------------------------


def test_get_run_maps_the_workflow_run() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == f"{BASE}/actions/runs/700"
        return httpx.Response(
            200,
            json={
                "id": 700,
                "name": "CI",
                "event": "pull_request",
                "head_branch": "agent/issue-5",
                "head_sha": "a" * 40,
                "status": "completed",
                "conclusion": "failure",
                "run_attempt": 2,
                "html_url": "https://github.com/octo/planner/actions/runs/700",
            },
        )

    run = make_client(handler).get_run(700)

    assert (run.name, run.head_branch, run.conclusion, run.attempt) == (
        "CI",
        "agent/issue-5",
        "failure",
        2,
    )


def test_failed_job_logs_follow_the_redirect_without_the_token() -> None:
    seen: list[httpx.Request] = []
    log = "\n".join(f"2026-12-10T10:00:{i:02d}.1234567Z line {i}" for i in range(50))

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        url = str(request.url)
        if url.startswith(f"{BASE}/actions/runs/700/jobs"):
            assert request.url.params["filter"] == "latest"
            return httpx.Response(
                200,
                json={
                    "jobs": [
                        {"id": 1, "name": "Check code", "conclusion": "failure"},
                        {"id": 2, "name": "Build", "conclusion": "skipped"},
                    ]
                },
            )
        if url == f"{BASE}/actions/jobs/1/logs":
            return httpx.Response(302, headers={"location": "https://logs.example.net/job1"})
        if url == "https://logs.example.net/job1":
            return httpx.Response(200, text=log)
        raise AssertionError(f"unexpected {url}")

    logs = make_client(handler).failed_job_logs(700, tail_lines=3)

    assert logs == [("Check code", "line 47\nline 48\nline 49")]
    download = seen[-1]
    assert download.url.host == "logs.example.net"
    assert "authorization" not in download.headers


def test_merge_pr_pins_the_head_and_is_not_retried_after_a_server_error() -> None:
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(502)

    with pytest.raises(GitHubError):
        make_client(handler).merge_pr(5, "a" * 40, "squash")

    assert len(calls) == 1
    assert calls[0].method == "PUT" and str(calls[0].url) == f"{BASE}/pulls/5/merge"
    assert json.loads(calls[0].content) == {"sha": "a" * 40, "merge_method": "squash"}


def test_merge_pr_raises_when_the_head_moved() -> None:
    client = make_client(
        lambda _: httpx.Response(409, json={"message": "Head branch was modified"})
    )

    with pytest.raises(GitHubError, match="Head branch was modified"):
        client.merge_pr(5, "a" * 40, "squash")


@pytest.mark.parametrize("status", [204, 404, 422])
def test_delete_branch_accepts_a_branch_that_is_already_gone(status: int) -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(status)

    make_client(handler).delete_branch("agent/issue-5")

    assert seen[0].method == "DELETE"
    assert str(seen[0].url) == f"{BASE}/git/refs/heads/agent/issue-5"


def test_convert_to_draft_uses_graphql_and_rerun_posts() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.path.endswith("/pulls/5"):
            return httpx.Response(200, json={"node_id": "PR_node"})
        if request.url.path == "/graphql":
            return httpx.Response(200, json={"data": {}})
        return httpx.Response(201)

    client = make_client(handler)
    client.convert_to_draft(5)
    client.rerun_failed_jobs(700)

    mutation = json.loads(seen[1].content)
    assert "convertPullRequestToDraft" in mutation["query"]
    assert mutation["variables"] == {"id": "PR_node"}
    assert seen[2].method == "POST"
    assert str(seen[2].url) == f"{BASE}/actions/runs/700/rerun-failed-jobs"


def test_update_issue_body_patches_only_the_body() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json=issue_json(7))

    make_client(handler).update_issue_body(7, "- [x] done")

    assert seen[0].method == "PATCH" and str(seen[0].url) == f"{BASE}/issues/7"
    assert json.loads(seen[0].content) == {"body": "- [x] done"}
