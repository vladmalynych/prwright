"""Reconciler.plan over the main state x fact combinations (README 6.3, R10, R15)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from prwright.config import Config
from prwright.github.fake import FakeGitHub
from prwright.models import Issue, PullRequest
from prwright.reconciler import Brief, Halt, Implement, Noop, Reconciler, Validate
from prwright.snapshot import IssueSnapshot, SliceFacts, SnapshotBuilder
from prwright.state import Approval, BotState, BriefInfo, HaltReason, Role
from prwright.status import StatusStore

NOW = datetime(2026, 12, 2, tzinfo=UTC)


def issue(
    n: int, state: str = "open", reason: str | None = None, labels: tuple[str, ...] = ()
) -> Issue:
    return Issue(
        number=n,
        id=1000 + n,
        title=f"#{n}",
        body="",
        state=state,  # type: ignore[arg-type]
        author="owner",
        labels=labels,
        state_reason=reason,
    )  # type: ignore[arg-type]


def pr(n: int, draft: bool = False) -> PullRequest:
    return PullRequest(
        number=n,
        title="t",
        head_branch="agent/issue-1",
        head_sha="a" * 40,
        base_branch="master",
        state="open",
        draft=draft,
    )


def state(
    n: int, role: Role, approved: bool = True, brief: str | None = None, brief_at: datetime = NOW
) -> BotState:
    s = BotState(issue=n, role=role)
    if approved:
        s.approved = Approval(by="owner", comment_id=1, at=NOW)
    if brief:
        s.brief = BriefInfo(status=brief, at=brief_at)  # type: ignore[arg-type]
    return s


def slice_facts(
    n: int,
    *,
    brief: str | None = "plan:ready",
    closed: str | None = None,
    blockers: tuple[int, ...] = (),
    open_pr: PullRequest | None = None,
    blocker_closed_at: datetime | None = None,
) -> SliceFacts:
    st = "closed" if closed else "open"
    return SliceFacts(
        issue=issue(n, st, closed),
        state=state(n, Role.SLICE, approved=False, brief=brief),
        open_pr=open_pr,
        open_blockers=blockers,
        last_blocker_closed_at=blocker_closed_at,
    )


def parent_snap(*slices: SliceFacts, approved: bool = True) -> IssueSnapshot:
    return IssueSnapshot(
        issue=issue(28),
        state=state(28, Role.PARENT, approved, "plan:split"),
        kill_switch_on=True,
        stop_label_set=False,
        slices=slices,
    )


def single_snap(brief: str | None, open_pr: PullRequest | None = None) -> IssueSnapshot:
    return IssueSnapshot(
        issue=issue(52),
        state=state(52, Role.SINGLE, brief=brief),
        kill_switch_on=True,
        stop_label_set=False,
        open_pr=open_pr,
    )


plan = Reconciler().plan


@pytest.mark.parametrize(
    ("brief", "expected"),
    [
        (None, Brief(52)),
        ("plan:ready", Implement(52)),
        ("plan:needs-info", Halt(52, HaltReason.NEEDS_INFO, "brief status is plan:needs-info")),
    ],
)
def test_single_issue(brief: str | None, expected: object) -> None:
    assert plan(single_snap(brief)) == expected


def test_single_with_open_pr_is_noop() -> None:
    assert isinstance(plan(single_snap("plan:ready", open_pr=pr(9))), Noop)


def test_unapproved_waits() -> None:
    assert plan(parent_snap(slice_facts(51), approved=False)) == Noop("waiting for /ai-implement")


def test_kill_switch_halts() -> None:
    snap = parent_snap(slice_facts(51))
    off = IssueSnapshot(
        issue=snap.issue,
        state=snap.state,
        kill_switch_on=False,
        stop_label_set=False,
        slices=snap.slices,
    )
    step = plan(off)
    assert isinstance(step, Halt) and step.reason is HaltReason.STOPPED_BY_OWNER


def test_first_unblocked_slice_is_implemented() -> None:
    step = plan(parent_snap(slice_facts(51, blockers=(50,)), slice_facts(52)))
    assert step == Implement(52)


def test_slice_without_brief_is_briefed() -> None:
    assert plan(parent_snap(slice_facts(51, brief=None))) == Brief(51)


def test_stale_brief_is_rebriefed_after_blocker_merges() -> None:
    later = NOW + timedelta(hours=1)
    assert plan(parent_snap(slice_facts(52, blocker_closed_at=later))) == Brief(52)


def test_all_slices_completed_validates() -> None:  # R10
    snap = parent_snap(slice_facts(51, closed="completed"), slice_facts(52, closed="completed"))
    assert plan(snap) == Validate(28)


def test_not_planned_slice_halts_parent() -> None:  # R15
    step = plan(parent_snap(slice_facts(51, closed="not_planned"), slice_facts(52)))
    assert isinstance(step, Halt) and step.reason is HaltReason.SLICE_NOT_PLANNED


def test_draft_pr_halts_with_auto_clear() -> None:
    step = plan(parent_snap(slice_facts(51, open_pr=pr(64, draft=True))))
    assert isinstance(step, Halt) and step.reason is HaltReason.PR_NEEDS_HUMAN


def test_ready_pr_waits_for_merge() -> None:
    assert isinstance(plan(parent_snap(slice_facts(51, open_pr=pr(64)))), Noop)


def test_all_blocked_halts() -> None:
    step = plan(parent_snap(slice_facts(51, blockers=(99,))))
    assert isinstance(step, Halt) and step.reason is HaltReason.NO_UNBLOCKED_SLICE


def test_pr_needs_human_halt_clears_when_pr_ready() -> None:
    snap = parent_snap(slice_facts(51, closed="completed"), slice_facts(52))
    snap.state.halt(HaltReason.PR_NEEDS_HUMAN, "draft", by="test")
    assert plan(snap) == Implement(52)


def test_manual_halt_does_not_clear() -> None:
    snap = parent_snap(slice_facts(51))
    snap.state.halt(HaltReason.BLOCKED, "x", by="test")
    assert isinstance(plan(snap), Noop)


def test_kill_switch_is_off_unless_explicitly_enabled(monkeypatch: pytest.MonkeyPatch) -> None:
    """README 8.10: only PRWRIGHT_ENABLED == "true" enables the bot; unset fails closed."""
    config = Config.model_validate({"schema_version": 1, "repository": {"owner": "owner"}})
    gh = FakeGitHub()
    builder = SnapshotBuilder(gh, StatusStore(gh, "prwright[bot]"), config)
    monkeypatch.delenv("PRWRIGHT_ENABLED", raising=False)
    assert builder.kill_switch_on() is False
    monkeypatch.setenv("PRWRIGHT_ENABLED", "false")
    assert builder.kill_switch_on() is False
    monkeypatch.setenv("PRWRIGHT_ENABLED", "true")
    assert builder.kill_switch_on() is True
