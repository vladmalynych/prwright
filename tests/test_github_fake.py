"""FakeGitHub behaves like the port promises (README 3.5)."""

from __future__ import annotations

import pytest

from prwright.errors import GitHubError
from prwright.github.fake import FakeGitHub
from prwright.github.port import GitHubPort


def test_fake_satisfies_port() -> None:
    port: GitHubPort = FakeGitHub()
    assert port.get_default_branch_sha() == "0" * 40


def test_issues_comments_and_labels() -> None:
    gh = FakeGitHub()
    issue = gh.seed_issue("Parent", labels=["ai:ready"])
    human = gh.seed_comment(issue.number, "/approve")
    bot_id = gh.create_comment(issue.number, "status")
    gh.update_comment(bot_id, "status v2")
    gh.add_reaction(human.id, "eyes")
    gh.add_reaction(human.id, "eyes")
    gh.add_labels(issue.number, ["ai:ready", "ai:split"])
    gh.remove_label(issue.number, "ai:ready")

    comments = gh.list_comments(issue.number)
    assert [c.body for c in comments] == ["/approve", "status v2"]
    assert comments[1].author_type == "Bot"
    assert gh.reactions == [(human.id, "eyes")]
    assert gh.get_issue(issue.number).labels == ("ai:split",)


def test_sub_issues_dependencies_and_close() -> None:
    gh = FakeGitHub()
    parent = gh.seed_issue("Parent")
    a = gh.create_issue("A", "", "Task")
    b = gh.create_issue("B", "", "Task")
    gh.add_sub_issue(parent.number, a.id)
    gh.add_sub_issue(parent.number, a.id)  # idempotent, like 422 "already exists"
    gh.add_sub_issue(parent.number, b.id)
    gh.add_blocked_by(b.number, a.id)
    gh.close_issue(a.number, "completed")

    assert [i.number for i in gh.list_sub_issues(parent.number)] == [a.number, b.number]
    assert gh.get_parent(b.number) == parent
    assert gh.get_parent(parent.number) is None
    assert [i.number for i in gh.list_blocked_by(b.number)] == [a.number]
    assert gh.get_issue(a.number).state_reason == "completed"
    assert a.type_name == "Task" and a.author == "prwright[bot]"


def test_pull_requests_dispatch_and_runs() -> None:
    gh = FakeGitHub()
    pr = gh.create_pr("Fix", "agent/issue-1", "master", "body", draft=True)
    with pytest.raises(GitHubError):
        gh.create_pr("Again", "agent/issue-1", "master", "", draft=True)
    gh.update_pr_body(pr.number, "new body")
    gh.mark_ready_for_review(pr.number)
    gh.dispatch("aib-advance.yml", "master", {"issue": "1"})
    gh.seed_run(10, "queued")

    found = gh.find_pr_by_head("agent/issue-1")
    assert found is not None and found.body == "new body" and not found.draft
    assert gh.find_pr_by_head("agent/issue-2") is None
    assert gh.dispatches == [("aib-advance.yml", {"issue": "1"})]
    assert gh.run_in_progress(10) is True


def test_unknown_issue_raises() -> None:
    with pytest.raises(GitHubError):
        FakeGitHub().get_issue(99)
