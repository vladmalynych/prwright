"""StatusStore: lookup rules (R-STATE-3) and the comment-id cache."""

from __future__ import annotations

from prwright.github.fake import FakeGitHub
from prwright.models import Comment
from prwright.state import BotState, Role
from prwright.status import StatusStore

BOT = "prwright[bot]"


class CountingGitHub(FakeGitHub):
    """Counts the expensive full-thread reads."""

    def __init__(self) -> None:
        super().__init__(owner="owner", bot_login=BOT)
        self.thread_reads = 0

    def list_comments(self, n: int) -> list[Comment]:
        self.thread_reads += 1
        return super().list_comments(n)


def test_thread_is_scanned_once_per_issue() -> None:
    gh = CountingGitHub()
    issue = gh.seed_issue("x").number
    store = StatusStore(gh, BOT)
    store.save(BotState(issue=issue, role=Role.SINGLE))
    for _ in range(3):
        loaded = store.load(issue)
        assert loaded is not None
        store.save(loaded.state, expected_revision=loaded.state.revision)
    assert gh.thread_reads == 1  # the first save's lookup; afterwards the cached id is used


def test_deleted_comment_falls_back_to_a_scan() -> None:
    gh = CountingGitHub()
    issue = gh.seed_issue("x").number
    store = StatusStore(gh, BOT)
    comment_id = store.save(BotState(issue=issue, role=Role.SINGLE))
    del gh.comments[comment_id]
    assert store.load(issue) is None


def test_foreign_status_lookalike_is_ignored() -> None:
    gh = CountingGitHub()
    issue = gh.seed_issue("x").number
    real = StatusStore(gh, BOT)
    real.save(BotState(issue=issue, role=Role.PARENT))
    body = gh.get_comment(next(iter(gh.comments)))
    assert body is not None
    gh.seed_comment(issue, body.body, author="mallory")  # same text, wrong author
    loaded = StatusStore(gh, BOT).load(issue)
    assert loaded is not None and loaded.state.role is Role.PARENT
