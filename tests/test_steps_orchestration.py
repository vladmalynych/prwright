"""End-to-end orchestration over FakeGitHub: command → advance → event → reconcile.

Covers R4, R10, R12 and R16 (SPEC 12.2) through the real Applier.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from prwright.apply import Applier
from prwright.config import Config, OutputConfig, SecretsConfig
from prwright.context import RunContext
from prwright.github.fake import FakeGitHub
from prwright.models import WorkflowRun
from prwright.neutralize import OutputNeutralizer
from prwright.proposals import CreateSlices, ProposalSet, SliceSpec
from prwright.secrets import SecretScanner
from prwright.state import BotState, BriefInfo, Phase, Role, RunInfo, utcnow
from prwright.steps.advance import AdvanceStep
from prwright.steps.command import CommandStep, parse_command
from prwright.steps.event import EventStep
from prwright.steps.reconcile import ReconcileStep

NOW = datetime(2026, 12, 2, tzinfo=UTC)


@pytest.fixture(autouse=True)
def bot_enabled(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PRWRIGHT_ENABLED", "true")


@pytest.fixture
def gh() -> FakeGitHub:
    return FakeGitHub(owner="owner", bot_login="prwright[bot]")


@pytest.fixture
def ctx(gh: FakeGitHub, tmp_path: Path) -> RunContext:
    config = Config.model_validate({"schema_version": 1, "repository": {"owner": "owner"}})
    return RunContext(config=config, github=gh, repo="owner/repo", workdir=tmp_path, run_id=500)


def apply(ctx: RunContext, *sets: ProposalSet) -> None:
    applier = Applier(
        ctx,
        scanner=SecretScanner([], SecretsConfig()),
        neutralizer=OutputNeutralizer(OutputConfig(), ctx.repo),
        sleep=lambda _: None,
    )
    for proposals in sets:
        report = applier.apply(proposals)
        assert not report.failed, report.failed


def state_of(ctx: RunContext, n: int) -> BotState:
    loaded = ctx.store.load(n)
    assert loaded is not None
    return loaded.state


def comment_event(
    gh: FakeGitHub,
    n: int,
    body: str,
    *,
    login: str = "owner",
    user_type: str = "User",
    association: str = "OWNER",
    sender_type: str = "User",
) -> dict[str, Any]:
    comment = gh.seed_comment(
        n, body, author=login, author_association=association, author_type=user_type
    )
    issue: dict[str, Any] = (
        {"number": n, "labels": [{"name": label} for label in gh.get_issue(n).labels]}
        if n in gh.issues
        else {"number": n, "labels": [], "pull_request": {}}
    )
    return {
        "action": "created",
        "issue": issue,
        "comment": {
            "id": comment.id,
            "body": body,
            "author_association": association,
            "user": {"login": login, "type": user_type},
        },
        "sender": {"login": login, "type": sender_type},
    }


def split_parent(ctx: RunContext, gh: FakeGitHub, slices: int = 2) -> tuple[int, list[int]]:
    """A parent that was briefed `plan:split` and split into `slices` sub-issues."""
    parent = gh.seed_issue("Parent")
    ctx.store.save(
        BotState(
            issue=parent.number,
            role=Role.PARENT,
            phase=Phase.PLANNED,
            brief=BriefInfo(status="plan:split", at=NOW),
        )
    )
    specs = tuple(SliceSpec(title=f"Slice {k}", body="body") for k in range(1, slices + 1))
    apply(
        ctx,
        ProposalSet(
            step="brief",
            target={"issue": parent.number},
            proposals=[CreateSlices(id="p1", parent=parent.number, slices=specs)],
        ),
    )
    return parent.number, list(gh.sub_issues[parent.number])


# --- command --------------------------------------------------------------------------------


def test_ai_implement_on_split_parent_records_approval_and_advances(
    ctx: RunContext, gh: FakeGitHub
) -> None:
    parent, _ = split_parent(ctx, gh)
    event = comment_event(gh, parent, "/ai-implement")
    apply(ctx, CommandStep(ctx).handle(event))

    state = state_of(ctx, parent)
    assert state.approved is not None and state.approved.comment_id == event["comment"]["id"]
    assert state.halted is None
    assert gh.dispatches == [("agent-advance.yml", {"target": str(parent)})]
    assert [r for _, r in gh.reactions] == ["eyes", "rocket"]
    assert "ai:approved" in gh.get_issue(parent).labels


def test_ai_implement_on_a_slice_approves_the_parent(ctx: RunContext, gh: FakeGitHub) -> None:
    parent, slices = split_parent(ctx, gh)
    apply(ctx, CommandStep(ctx).handle(comment_event(gh, slices[1], "/ai-implement")))
    assert state_of(ctx, parent).approved is not None
    assert gh.dispatches == [("agent-advance.yml", {"target": str(parent)})]


def test_ai_implement_on_unplanned_single_dispatches_the_brief(
    ctx: RunContext, gh: FakeGitHub
) -> None:
    issue = gh.seed_issue("Single")
    apply(ctx, CommandStep(ctx).handle(comment_event(gh, issue.number, "/ai-implement")))
    state = state_of(ctx, issue.number)
    assert state.role == Role.SINGLE and state.approved is not None
    assert gh.dispatches == [("agent-brief.yml", {"issue": str(issue.number)})]


@pytest.mark.parametrize(
    "kwargs",
    [
        {"login": "prwright[bot]", "user_type": "Bot", "association": "NONE", "sender_type": "Bot"},
        {"login": "github-actions[bot]", "user_type": "Bot", "sender_type": "Bot"},
        {"login": "stranger", "association": "CONTRIBUTOR"},
    ],
)
def test_non_owner_or_bot_comments_are_ignored_r16(
    ctx: RunContext, gh: FakeGitHub, kwargs: dict[str, str]
) -> None:
    parent, _ = split_parent(ctx, gh)
    proposals = CommandStep(ctx).handle(comment_event(gh, parent, "/ai-implement", **kwargs))
    assert [p.kind for p in proposals.proposals] == ["noop"]


def test_marker_comment_is_ignored_r16(ctx: RunContext, gh: FakeGitHub) -> None:
    parent, _ = split_parent(ctx, gh)
    body = "/ai-implement\n<!-- prwright:report v1 pr=1 run=2 -->"
    proposals = CommandStep(ctx).handle(comment_event(gh, parent, body))
    apply(ctx, proposals)
    assert [p.kind for p in proposals.proposals] == ["noop"]
    assert gh.dispatches == [] and gh.reactions == []


def test_lookalike_commands_never_dispatch_r12(ctx: RunContext, gh: FakeGitHub) -> None:
    issue = gh.seed_issue("Single")
    fixture = comment_event(gh, issue.number, "/ai-fixture")
    apply(ctx, CommandStep(ctx).handle(fixture))
    assert gh.dispatches == []
    assert gh.reactions == [(fixture["comment"]["id"], "confused")]
    assert ctx.store.load(issue.number) is None  # no approval recorded

    fixes = CommandStep(ctx).handle(comment_event(gh, issue.number, "/fixes the bug"))
    assert [p.kind for p in fixes.proposals] == ["noop"]


def test_command_grammar_keeps_multiline_text_r12() -> None:
    assert parse_command("/ai-fixture") is None
    assert parse_command("/ai-fix-later") is None
    parsed = parse_command("/ai-fix rename it\r\nand add a test\n")
    assert parsed is not None and parsed.verb == "fix"
    assert parsed.args == "rename it\nand add a test"
    legacy = parse_command("/fix please")
    assert legacy is not None and legacy.legacy and legacy.args == "please"


def test_ai_fix_on_agent_pr_dispatches_implement(ctx: RunContext, gh: FakeGitHub) -> None:
    issue = gh.seed_issue("Single")
    pr = gh.seed_pr(f"agent/issue-{issue.number}", draft=False)
    event = comment_event(gh, pr.number, "/ai-fix rename the helper")
    apply(ctx, CommandStep(ctx).handle(event))
    assert gh.dispatches == [
        (
            "agent-implement.yml",
            {
                "issue": str(issue.number),
                "pr": str(pr.number),
                "request_comment": str(event["comment"]["id"]),
            },
        )
    ]


# --- advance, event, reconcile ----------------------------------------------------------------


def test_advance_briefs_the_first_slice(ctx: RunContext, gh: FakeGitHub) -> None:
    parent, slices = split_parent(ctx, gh)
    apply(ctx, CommandStep(ctx).handle(comment_event(gh, parent, "/ai-implement")))
    gh.dispatches.clear()

    apply(ctx, AdvanceStep(ctx).run(parent))
    assert gh.dispatches == [("agent-brief.yml", {"issue": str(slices[0])})]
    assert state_of(ctx, parent).phase == Phase.ADVANCING
    slice_state = state_of(ctx, slices[0])
    assert slice_state.role == Role.SLICE and slice_state.parent == parent
    assert slice_state.phase == Phase.PLANNING


def test_closing_the_last_slice_leads_to_validate_r10(ctx: RunContext, gh: FakeGitHub) -> None:
    parent, slices = split_parent(ctx, gh)
    apply(ctx, CommandStep(ctx).handle(comment_event(gh, parent, "/ai-implement")))
    for n in slices:
        gh.close(n, "completed")
    gh.dispatches.clear()

    closed = {
        "action": "closed",
        "issue": {"number": slices[-1]},
        "sender": {"login": "owner", "type": "User"},
    }
    apply(ctx, EventStep(ctx).handle(closed))
    assert gh.dispatches == [("agent-advance.yml", {"target": str(parent)})]

    apply(ctx, AdvanceStep(ctx).run(slices[-1]))  # a slice target is re-targeted to its parent
    assert gh.dispatches[-1] == ("agent-validate.yml", {"parent": str(parent)})
    assert state_of(ctx, parent).phase == Phase.VALIDATING
    assert "ai:validating" in gh.get_issue(parent).labels


def test_reconcile_advances_a_parent_whose_slices_all_closed_r10(
    ctx: RunContext, gh: FakeGitHub
) -> None:
    parent, slices = split_parent(ctx, gh)
    apply(ctx, CommandStep(ctx).handle(comment_event(gh, parent, "/ai-implement")))
    for n in slices:
        gh.close(n, "completed")
    step = ReconcileStep(ctx)
    apply(ctx, *step.run(step.managed_open_issues()))
    assert gh.dispatches[-1] == ("agent-validate.yml", {"parent": str(parent)})


def test_bot_closed_or_opened_issues_are_ignored(ctx: RunContext, gh: FakeGitHub) -> None:
    parent, slices = split_parent(ctx, gh)
    for action, n in (("closed", slices[0]), ("opened", parent)):
        event = {
            "action": action,
            "issue": {"number": n, "user": {"login": "owner"}},
            "sender": {"login": "prwright[bot]", "type": "Bot"},
        }
        assert [p.kind for p in EventStep(ctx).handle(event).proposals] == ["noop"]


def test_owner_opened_issue_starts_planning(ctx: RunContext, gh: FakeGitHub) -> None:
    issue = gh.seed_issue("New")
    event = {
        "action": "opened",
        "issue": {"number": issue.number, "user": {"login": "owner"}},
        "sender": {"login": "owner", "type": "User"},
    }
    apply(ctx, EventStep(ctx).handle(event))
    state = state_of(ctx, issue.number)
    assert state.role == Role.SINGLE and state.phase == Phase.PLANNING
    assert state.approved is None  # cascade.auto_approve is off by default
    assert gh.dispatches == [("agent-brief.yml", {"issue": str(issue.number)})]


def issues_event(action: str, number: int) -> dict[str, Any]:
    return {
        "action": action,
        "issue": {"number": number, "user": {"login": "owner"}},
        "sender": {"login": "owner", "type": "User"},
    }


@pytest.fixture
def auto_ctx(gh: FakeGitHub, tmp_path: Path) -> RunContext:
    config = Config.model_validate(
        {
            "schema_version": 1,
            "repository": {"owner": "owner"},
            "cascade": {"auto_approve": True},
        }
    )
    return RunContext(config=config, github=gh, repo="owner/repo", workdir=tmp_path, run_id=500)


def test_auto_approve_approves_a_new_owner_issue(auto_ctx: RunContext, gh: FakeGitHub) -> None:
    issue = gh.seed_issue("New")
    apply(auto_ctx, EventStep(auto_ctx).handle(issues_event("opened", issue.number)))
    state = state_of(auto_ctx, issue.number)
    assert state.approved is not None
    assert state.approved.by == "owner" and state.approved.comment_id is None
    assert state.role == Role.SINGLE and state.phase == Phase.PLANNING
    assert gh.dispatches == [("agent-brief.yml", {"issue": str(issue.number)})]
    assert "approved automatically" in gh.comments_on(issue.number)[-1].body


def test_auto_approve_skips_sub_issues_and_reopened_issues(
    auto_ctx: RunContext, gh: FakeGitHub
) -> None:
    parent = gh.seed_issue("Parent")
    child = gh.seed_issue("Child")
    gh.add_sub_issue(parent.number, child.id)
    apply(auto_ctx, EventStep(auto_ctx).handle(issues_event("opened", child.number)))
    assert state_of(auto_ctx, child.number).approved is None

    halted = gh.seed_issue("Halted")
    auto_ctx.store.save(BotState(issue=halted.number, role=Role.SINGLE, phase=Phase.HALTED))
    apply(auto_ctx, EventStep(auto_ctx).handle(issues_event("reopened", halted.number)))
    assert state_of(auto_ctx, halted.number).approved is None


def test_reconcile_clears_agent_running_for_a_dead_run_r4(ctx: RunContext, gh: FakeGitHub) -> None:
    issue = gh.seed_issue("Single", labels=["agent:running", "bug"])
    ctx.store.save(
        BotState(
            issue=issue.number,
            role=Role.SINGLE,
            phase=Phase.IMPLEMENTING,
            run=RunInfo(kind="implement", run_id=99, started_at=NOW),
        )
    )
    gh.seed_run(99, "completed")

    apply(ctx, *ReconcileStep(ctx).run([issue.number]))
    state = state_of(ctx, issue.number)
    assert state.run is not None and state.run.result == "error"
    labels = set(gh.get_issue(issue.number).labels)
    assert "agent:running" not in labels and "bug" in labels


def test_reconcile_keeps_a_live_run(ctx: RunContext, gh: FakeGitHub) -> None:
    issue = gh.seed_issue("Single")
    ctx.store.save(
        BotState(
            issue=issue.number,
            role=Role.SINGLE,
            phase=Phase.IMPLEMENTING,
            run=RunInfo(kind="implement", run_id=99, started_at=NOW),
        )
    )
    gh.seed_run(99, "in_progress")
    apply(ctx, *ReconcileStep(ctx).run([issue.number]))
    assert state_of(ctx, issue.number).run.result is None  # type: ignore[union-attr]
    assert "agent:running" in gh.get_issue(issue.number).labels


# --- runs that died without recording it ------------------------------------------------------


def phantom_slice(
    ctx: RunContext, gh: FakeGitHub, *, age: timedelta = timedelta(hours=2)
) -> tuple[int, int]:
    """An approved split whose first slice still looks queued: its run died unrecorded."""
    parent, slices = split_parent(ctx, gh)
    apply(ctx, CommandStep(ctx).handle(comment_event(gh, parent, "/ai-implement")))
    ctx.store.save(
        BotState(
            issue=slices[0],
            role=Role.SLICE,
            parent=parent,
            phase=Phase.QUEUED,
            brief=BriefInfo(status="plan:ready", at=NOW),
            run=RunInfo(kind="implement", run_id=0, started_at=utcnow() - age),
        )
    )
    gh.dispatches.clear()
    return parent, slices[0]


def active_run(title: str) -> WorkflowRun:
    return WorkflowRun(
        id=7,
        name="Agent implement",
        event="workflow_dispatch",
        head_branch="master",
        head_sha="0" * 40,
        status="in_progress",
        title=title,
    )


def test_reconcile_repairs_a_dead_dispatch_and_advances_in_one_sweep(
    ctx: RunContext, gh: FakeGitHub
) -> None:
    _, slice_ = phantom_slice(ctx, gh)
    gh.active_runs["agent-implement.yml"] = [active_run("Agent implement #999")]

    step = ReconcileStep(ctx)
    for proposals in step.run(step.managed_open_issues()):  # applied one by one, like the CLI
        apply(ctx, proposals)

    assert state_of(ctx, slice_).run is not None
    assert ("agent-implement.yml", {"issue": str(slice_)}) in gh.dispatches


@pytest.mark.parametrize("title", ["Agent implement #{slice}", "Agent implement"])
def test_a_matching_or_unnamed_active_run_keeps_the_slice_busy(
    ctx: RunContext, gh: FakeGitHub, title: str
) -> None:
    _, slice_ = phantom_slice(ctx, gh)
    gh.active_runs["agent-implement.yml"] = [active_run(title.format(slice=slice_))]

    step = ReconcileStep(ctx)
    apply(ctx, *step.run(step.managed_open_issues()))

    assert state_of(ctx, slice_).run.result is None  # type: ignore[union-attr]
    assert not any(w == "agent-implement.yml" for w, _ in gh.dispatches)


def test_a_fresh_dispatch_is_alive_before_its_run_appears(ctx: RunContext, gh: FakeGitHub) -> None:
    _, slice_ = phantom_slice(ctx, gh, age=timedelta(minutes=2))

    step = ReconcileStep(ctx)
    apply(ctx, *step.run(step.managed_open_issues()))

    assert state_of(ctx, slice_).run.result is None  # type: ignore[union-attr]


def test_ai_implement_repairs_a_dead_slice_run_and_resumes(ctx: RunContext, gh: FakeGitHub) -> None:
    parent, slice_ = phantom_slice(ctx, gh)

    apply(ctx, CommandStep(ctx).handle(comment_event(gh, parent, "/ai-implement")))
    assert state_of(ctx, slice_).run.result == "error"  # type: ignore[union-attr]
    assert gh.dispatches == [("agent-advance.yml", {"target": str(parent)})]

    apply(ctx, AdvanceStep(ctx).run(parent))
    assert ("agent-implement.yml", {"issue": str(slice_)}) in gh.dispatches
