"""`ci` step (README 6.8): merge on green, re-run, fix rounds, hand-off, all via the Applier."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from prwright.apply import Applier
from prwright.config import Config, OutputConfig, SecretsConfig
from prwright.context import RunContext
from prwright.github.fake import FakeGitHub
from prwright.markers import BRIEF_MARKER
from prwright.models import PullRequest, WorkflowRun
from prwright.neutralize import OutputNeutralizer
from prwright.proposals import MergePr, ProposalSet
from prwright.secrets import SecretScanner
from prwright.state import Approval, BotState, HaltReason, Phase, PrInfo, Role, RunInfo
from prwright.steps.ci import CiStep
from prwright.steps.event import EventStep
from prwright.steps.support import ProposalBuilder, build_follow_ups

NOW = datetime(2026, 12, 2, tzinfo=UTC)
READY = "agent:ready-for-human"


@pytest.fixture(autouse=True)
def bot_enabled(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PRWRIGHT_ENABLED", "true")


@pytest.fixture
def gh() -> FakeGitHub:
    return FakeGitHub(owner="owner", bot_login="prwright[bot]")


def make_ctx(gh: FakeGitHub, tmp_path: Path, **ci: Any) -> RunContext:
    config = Config.model_validate(
        {
            "schema_version": 1,
            "repository": {"owner": "owner"},
            "ci": {"workflow": "CI", "auto_merge": True, **ci},
        }
    )
    return RunContext(config=config, github=gh, repo="owner/repo", workdir=tmp_path, run_id=500)


@pytest.fixture
def ctx(gh: FakeGitHub, tmp_path: Path) -> RunContext:
    return make_ctx(gh, tmp_path)


def applier(ctx: RunContext) -> Applier:
    return Applier(
        ctx,
        scanner=SecretScanner([], SecretsConfig()),
        neutralizer=OutputNeutralizer(OutputConfig(), ctx.repo),
        sleep=lambda _: None,
    )


def apply(ctx: RunContext, proposals: ProposalSet) -> None:
    report = applier(ctx).apply(proposals)
    assert not report.failed and not report.skipped, (report.failed, report.skipped)


def kinds(proposals: ProposalSet) -> list[str]:
    return [p.kind for p in proposals.proposals]


def state_of(ctx: RunContext, n: int) -> BotState:
    loaded = ctx.store.load(n)
    assert loaded is not None
    return loaded.state


def agent_pr(
    ctx: RunContext,
    gh: FakeGitHub,
    *,
    parent: int | None = None,
    last_result: str = "approved",
    draft: bool = False,
    labels: tuple[str, ...] = (READY,),
    ci_fixes: int = 0,
) -> tuple[int, PullRequest]:
    """An issue whose agent PR is open, as `implement apply` leaves it."""
    issue = gh.seed_issue("Work").number
    if parent is not None:
        gh.add_sub_issue(parent, gh.issues[issue].id)
    pr = gh.seed_pr(
        f"agent/issue-{issue}", draft=draft, labels=labels, body=f"Closes #{issue}\n\nDone."
    )
    ctx.store.save(
        BotState(
            issue=issue,
            role=Role.SLICE if parent is not None else Role.SINGLE,
            parent=parent,
            phase=Phase.PR_OPEN,
            ci_fixes=ci_fixes,
            pr=PrInfo(number=pr.number, branch=pr.head_branch, last_result=last_result),
            run=RunInfo(kind="implement", run_id=9, started_at=NOW, result=last_result),
        )
    )
    return issue, pr


def ci_event(
    gh: FakeGitHub,
    pr: PullRequest,
    conclusion: str = "success",
    *,
    attempt: int = 1,
    name: str = "CI",
    run_id: int = 700,
    head_sha: str | None = None,
) -> dict[str, Any]:
    run = WorkflowRun(
        id=run_id,
        name=name,
        event="pull_request",
        head_branch=pr.head_branch,
        head_sha=head_sha or pr.head_sha,
        status="completed",
        conclusion=conclusion,
        attempt=attempt,
        url=f"https://github.com/owner/repo/actions/runs/{run_id}",
    )
    gh.seed_workflow_run(run)
    return {
        "action": "completed",
        "workflow_run": {
            "id": run.id,
            "name": run.name,
            "event": run.event,
            "head_branch": run.head_branch,
            "head_sha": run.head_sha,
            "conclusion": run.conclusion,
            "run_attempt": run.attempt,
            "html_url": run.url,
        },
    }


# --- CI passed -----------------------------------------------------------------------------


def test_green_ci_merges_an_approved_pr_and_closes_its_issue(
    ctx: RunContext, gh: FakeGitHub
) -> None:
    issue, pr = agent_pr(ctx, gh)

    apply(ctx, CiStep(ctx).handle(ci_event(gh, pr)))

    assert gh.merges == [(pr.number, pr.head_sha, "squash")]
    assert gh.deleted_branches == [pr.head_branch]
    assert not gh.issues[issue].is_open
    assert state_of(ctx, issue).phase == Phase.MERGED
    assert gh.dispatches == []  # a single issue has no cascade to advance


def test_green_ci_on_a_slice_advances_its_parent(ctx: RunContext, gh: FakeGitHub) -> None:
    parent = gh.seed_issue("Parent").number
    ctx.store.save(BotState(issue=parent, role=Role.PARENT, phase=Phase.ADVANCING))
    _, pr = agent_pr(ctx, gh, parent=parent)

    apply(ctx, CiStep(ctx).handle(ci_event(gh, pr)))

    assert gh.merges and gh.dispatches == [("agent-advance.yml", {"target": str(parent)})]


@pytest.mark.parametrize(
    ("setup", "reason"),
    [
        ({"draft": True}, "is a draft"),
        ({"last_result": "needs-human", "labels": ()}, "not labelled"),
        ({"labels": (READY, "agent:deps-change")}, "changes dependencies"),
        ({"last_result": "needs-human"}, "did not approve"),
    ],
)
def test_green_ci_leaves_prs_that_need_the_owner(
    ctx: RunContext, gh: FakeGitHub, setup: dict[str, Any], reason: str
) -> None:
    _, pr = agent_pr(ctx, gh, **setup)

    proposals = CiStep(ctx).handle(ci_event(gh, pr))

    assert kinds(proposals) == ["noop"]
    assert reason in proposals.proposals[0].reason  # type: ignore[union-attr]


def test_green_ci_does_nothing_without_auto_merge(gh: FakeGitHub, tmp_path: Path) -> None:
    ctx = make_ctx(gh, tmp_path, auto_merge=False)
    _, pr = agent_pr(ctx, gh)

    assert kinds(CiStep(ctx).handle(ci_event(gh, pr))) == ["noop"]


@pytest.mark.parametrize(
    "event_change",
    [
        {"name": "Other workflow"},
        {"head_sha": "f" * 40},  # the PR moved on after this run
    ],
)
def test_foreign_or_stale_runs_are_ignored(
    ctx: RunContext, gh: FakeGitHub, event_change: dict[str, Any]
) -> None:
    _, pr = agent_pr(ctx, gh)

    assert kinds(CiStep(ctx).handle(ci_event(gh, pr, **event_change))) == ["noop"]


def test_nothing_happens_while_a_run_is_in_flight_or_the_bot_is_off(
    ctx: RunContext, gh: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    issue, pr = agent_pr(ctx, gh)
    state = state_of(ctx, issue)
    state.run = RunInfo(kind="fix", run_id=0, started_at=NOW)
    ctx.store.save(state, expected_revision=state.revision)
    assert kinds(CiStep(ctx).handle(ci_event(gh, pr))) == ["noop"]

    state = state_of(ctx, issue)
    state.run = RunInfo(kind="fix", run_id=1, started_at=NOW, result="approved")
    ctx.store.save(state, expected_revision=state.revision)
    monkeypatch.setenv("PRWRIGHT_ENABLED", "false")
    assert kinds(CiStep(ctx).handle(ci_event(gh, pr))) == ["noop"]


def test_the_applier_rechecks_a_merge_against_live_state(ctx: RunContext, gh: FakeGitHub) -> None:
    issue, pr = agent_pr(ctx, gh, last_result="needs-human")
    forged = ProposalSet(step="ci", target={"issue": issue})
    forged.add(MergePr(id="p1", pr=pr.number, issue=issue, head_sha=pr.head_sha))

    report = applier(ctx).apply(forged)

    assert "the reviewer did not approve" in report.failed["p1"]
    assert gh.merges == []


# --- CI failed -----------------------------------------------------------------------------


def test_a_first_failure_reruns_the_failed_jobs(ctx: RunContext, gh: FakeGitHub) -> None:
    _, pr = agent_pr(ctx, gh)

    apply(ctx, CiStep(ctx).handle(ci_event(gh, pr, "failure", attempt=1)))

    assert gh.reruns == [700]
    assert gh.merges == [] and gh.dispatches == []


def test_a_repeated_failure_starts_a_fix_round_with_the_run(
    ctx: RunContext, gh: FakeGitHub
) -> None:
    issue, pr = agent_pr(ctx, gh)

    apply(ctx, CiStep(ctx).handle(ci_event(gh, pr, "failure", attempt=2)))

    assert gh.dispatches == [
        ("agent-implement.yml", {"issue": str(issue), "pr": str(pr.number), "ci_run": "700"})
    ]
    state = state_of(ctx, issue)
    assert state.ci_fixes == 1 and state.phase == Phase.QUEUED
    assert state.run is not None and state.run.kind == "fix" and state.run.result is None


def test_without_reruns_the_first_failure_goes_straight_to_a_fix(
    gh: FakeGitHub, tmp_path: Path
) -> None:
    ctx = make_ctx(gh, tmp_path, reruns=0)
    _, pr = agent_pr(ctx, gh)

    apply(ctx, CiStep(ctx).handle(ci_event(gh, pr, "timed_out", attempt=1)))

    assert gh.reruns == [] and gh.dispatches[0][0] == "agent-implement.yml"


def test_used_up_fix_rounds_hand_the_pr_to_the_owner(ctx: RunContext, gh: FakeGitHub) -> None:
    parent = gh.seed_issue("Parent").number
    ctx.store.save(BotState(issue=parent, role=Role.PARENT, phase=Phase.ADVANCING))
    _, pr = agent_pr(ctx, gh, parent=parent, ci_fixes=2)

    apply(ctx, CiStep(ctx).handle(ci_event(gh, pr, "failure", attempt=2)))

    assert gh.prs[pr.number].draft
    comment = gh.comments_on(pr.number)[-1].body
    assert comment.startswith("@owner CI failed on this PR again")
    halted = state_of(ctx, parent).halted
    assert halted is not None and halted.reason == HaltReason.CI_FAILED and halted.auto_clear
    assert gh.dispatches == []


def test_a_cleared_ci_halt_lets_the_fixed_pr_merge(ctx: RunContext, gh: FakeGitHub) -> None:
    parent = gh.seed_issue("Parent").number
    ctx.store.save(BotState(issue=parent, role=Role.PARENT, phase=Phase.ADVANCING))
    _, pr = agent_pr(ctx, gh, parent=parent, ci_fixes=2)
    apply(ctx, CiStep(ctx).handle(ci_event(gh, pr, "failure", attempt=2)))

    # The owner fixes the PR and marks it ready; CI passes on the new head.
    gh.prs[pr.number] = PullRequest(**{**gh.prs[pr.number].__dict__, "draft": False})
    apply(ctx, CiStep(ctx).handle(ci_event(gh, gh.prs[pr.number], run_id=701)))

    assert gh.merges == [(pr.number, pr.head_sha, "squash")]
    assert gh.dispatches == [("agent-advance.yml", {"target": str(parent)})]


def test_an_owner_halt_blocks_the_merge(ctx: RunContext, gh: FakeGitHub) -> None:
    parent = gh.seed_issue("Parent").number
    ctx.store.save(BotState(issue=parent, role=Role.PARENT, phase=Phase.ADVANCING))
    state = state_of(ctx, parent)
    state.halt(HaltReason.STOPPED_BY_OWNER, "ai:stop", by="test")
    ctx.store.save(state, expected_revision=state.revision)
    _, pr = agent_pr(ctx, gh, parent=parent)

    assert kinds(CiStep(ctx).handle(ci_event(gh, pr))) == ["noop"]


# --- ticking proved criteria on merge (README 5.3) ---------------------------------------

ISSUE_BODY = "## Problem / outcome\nx\n\n### Acceptance criteria\n- [ ] one\n- [ ] two\n"
BRIEF_TEXT = (
    "STATUS: plan:ready\n" + BRIEF_MARKER + "\n## Implementation brief\n\n"
    "### Acceptance criteria\n- [ ] AC-1: both (issue 1, 2)\n- [ ] AC-2: unproved\n"
)


def proved_pr(ctx: RunContext, gh: FakeGitHub, **kw: Any) -> tuple[int, PullRequest, int]:
    issue, pr = agent_pr(ctx, gh, **kw)
    gh.issues[issue] = replace(gh.issues[issue], body=ISSUE_BODY)
    brief = gh.create_comment(issue, BRIEF_TEXT)
    state = state_of(ctx, issue)
    assert state.pr is not None
    state.pr.passed = ["AC-1"]
    ctx.store.save(state, expected_revision=state.revision)
    return issue, pr, brief


def test_auto_merge_ticks_the_proved_criteria(ctx: RunContext, gh: FakeGitHub) -> None:
    issue, pr, brief = proved_pr(ctx, gh)

    apply(ctx, CiStep(ctx).handle(ci_event(gh, pr)))

    assert gh.issues[issue].body.endswith("- [x] one\n- [x] two\n")
    brief_body = gh.comments[brief][1].body
    assert "- [x] AC-1: both" in brief_body and "- [ ] AC-2: unproved" in brief_body


def test_an_owner_merge_ticks_the_proved_criteria(ctx: RunContext, gh: FakeGitHub) -> None:
    issue, pr, _ = proved_pr(ctx, gh)
    gh.prs[pr.number] = replace(gh.prs[pr.number], state="closed", merged=True)
    gh.close(issue)
    event = {
        "action": "closed",
        "issue": {"number": issue, "user": {"login": "owner"}},
        "sender": {"login": "owner", "type": "User"},
    }

    apply(ctx, EventStep(ctx).handle(event))

    assert gh.issues[issue].body.endswith("- [x] one\n- [x] two\n")


def test_a_brief_the_bot_did_not_write_is_never_ticked(ctx: RunContext, gh: FakeGitHub) -> None:
    issue, pr, brief = proved_pr(ctx, gh)
    gh.comments[brief] = (issue, replace(gh.comments[brief][1], author="someone"))

    apply(ctx, CiStep(ctx).handle(ci_event(gh, pr)))

    assert gh.merges and "- [ ] one" in gh.issues[issue].body


# --- reviewer follow-ups on merge ---------------------------------------------------------

FOLLOW_UPS = ["- [FOLLOW-UP] cover the empty list\n  in a test", "- [FOLLOW-UP] ping @someone"]


def with_follow_ups(ctx: RunContext, issue: int) -> None:
    state = state_of(ctx, issue)
    assert state.pr is not None
    state.pr.follow_ups = list(FOLLOW_UPS)
    ctx.store.save(state, expected_revision=state.revision)


def follow_up_comments(gh: FakeGitHub, issue: int) -> list[str]:
    return [c.body for n, c in gh.comments.values() if n == issue and "follow-ups" in c.body]


def test_auto_merge_posts_the_follow_ups_on_the_parent(ctx: RunContext, gh: FakeGitHub) -> None:
    parent = gh.seed_issue("Feature").number
    ctx.store.save(BotState(issue=parent, role=Role.PARENT, phase=Phase.ADVANCING))
    issue, pr = agent_pr(ctx, gh, parent=parent)
    with_follow_ups(ctx, issue)

    apply(ctx, CiStep(ctx).handle(ci_event(gh, pr)))

    [body] = follow_up_comments(gh, parent)
    assert f"follow-ups from #{pr.number}, now merged" in body
    assert "- [ ] cover the empty list\n  in a test\n" in body
    assert "ping `@someone`" in body  # agent text is neutralized like every report
    assert follow_up_comments(gh, issue) == []


def test_a_single_issue_gets_its_own_follow_ups(ctx: RunContext, gh: FakeGitHub) -> None:
    issue, pr = agent_pr(ctx, gh)
    with_follow_ups(ctx, issue)

    apply(ctx, CiStep(ctx).handle(ci_event(gh, pr)))

    assert len(follow_up_comments(gh, issue)) == 1


def test_no_follow_ups_means_no_comment(ctx: RunContext, gh: FakeGitHub) -> None:
    _, pr = agent_pr(ctx, gh)

    proposals = CiStep(ctx).handle(ci_event(gh, pr))

    assert "post_report_comment" not in kinds(proposals)


def test_an_owner_merge_posts_the_follow_ups(ctx: RunContext, gh: FakeGitHub) -> None:
    issue, pr = agent_pr(ctx, gh, last_result="changes")
    with_follow_ups(ctx, issue)
    gh.prs[pr.number] = replace(gh.prs[pr.number], state="closed", merged=True)
    gh.close(issue)
    event = {
        "action": "closed",
        "issue": {"number": issue, "user": {"login": "owner"}},
        "sender": {"login": "owner", "type": "User"},
    }

    proposals = EventStep(ctx).handle(event)
    apply(ctx, proposals)

    assert "tick_criteria" not in kinds(proposals)  # nothing proved without an approval
    assert len(follow_up_comments(gh, issue)) == 1


# --- building follow-ups (cascade.follow_ups: build) --------------------------------------


def build_ctx(gh: FakeGitHub, tmp_path: Path) -> RunContext:
    config = Config.model_validate(
        {
            "schema_version": 1,
            "repository": {"owner": "owner"},
            "ci": {"workflow": "CI", "auto_merge": True},
            "cascade": {"follow_ups": "build"},
        }
    )
    return RunContext(config=config, github=gh, repo="owner/repo", workdir=tmp_path, run_id=500)


def approved_with_follow_ups(ctx: RunContext, issue: int, **fields: Any) -> None:
    state = state_of(ctx, issue)
    assert state.pr is not None
    state.pr.follow_ups = list(FOLLOW_UPS)
    state.approved = Approval(by="owner", at=NOW)
    for name, value in fields.items():
        setattr(state, name, value)
    ctx.store.save(state, expected_revision=state.revision)


def test_build_mode_opens_one_approved_follow_ups_issue(gh: FakeGitHub, tmp_path: Path) -> None:
    ctx = build_ctx(gh, tmp_path)
    issue, pr = agent_pr(ctx, gh)
    approved_with_follow_ups(ctx, issue)

    apply(ctx, CiStep(ctx).handle(ci_event(gh, pr)))

    [new] = [i for i in gh.issues.values() if i.title.startswith("Follow-ups for")]
    assert new.title == f"Follow-ups for #{issue}: Work"
    assert "### Acceptance criteria\n- [ ] cover the empty list in a test\n" in new.body
    assert "ping `@someone`" in new.body
    state = state_of(ctx, new.number)
    assert (state.role, state.follow_ups_of, state.phase) == (Role.SINGLE, issue, Phase.PLANNING)
    assert state.approved is not None and state.approved.by == "owner"
    assert ("agent-brief.yml", {"issue": str(new.number)}) in gh.dispatches
    assert any(f"built in #{new.number}" in c.body for n, c in gh.comments.values() if n == issue)


def test_a_slice_only_posts_its_follow_ups(gh: FakeGitHub, tmp_path: Path) -> None:
    ctx = build_ctx(gh, tmp_path)
    parent = gh.seed_issue("Feature").number
    ctx.store.save(BotState(issue=parent, role=Role.PARENT, phase=Phase.ADVANCING))
    issue, pr = agent_pr(ctx, gh, parent=parent)
    approved_with_follow_ups(ctx, issue)

    proposals = CiStep(ctx).handle(ci_event(gh, pr))

    assert "create_follow_up_issue" not in kinds(proposals)  # built at the acceptance


def test_follow_ups_of_follow_ups_are_only_posted(gh: FakeGitHub, tmp_path: Path) -> None:
    ctx = build_ctx(gh, tmp_path)
    issue, pr = agent_pr(ctx, gh)
    approved_with_follow_ups(ctx, issue, follow_ups_of=1)

    proposals = CiStep(ctx).handle(ci_event(gh, pr))

    assert "create_follow_up_issue" not in kinds(proposals)
    assert "post_report_comment" in kinds(proposals)


def test_a_repeated_apply_opens_and_briefs_the_issue_once(gh: FakeGitHub, tmp_path: Path) -> None:
    ctx = build_ctx(gh, tmp_path)
    issue, _ = agent_pr(ctx, gh)
    approved_with_follow_ups(ctx, issue)

    for _ in range(2):
        out = ProposalBuilder("ci", ctx.run_id, {"issue": issue})
        build_follow_ups(ctx, out.set, issue, state_of(ctx, issue), ["one"])
        apply(ctx, out.set)

    assert len([i for i in gh.issues.values() if i.title.startswith("Follow-ups")]) == 1
    assert len([d for d in gh.dispatches if d[0] == "agent-brief.yml"]) == 1


def test_an_unapproved_feature_gets_no_follow_ups_issue(gh: FakeGitHub, tmp_path: Path) -> None:
    ctx = build_ctx(gh, tmp_path)
    issue, _ = agent_pr(ctx, gh)
    out = ProposalBuilder("ci", ctx.run_id, {"issue": issue})
    build_follow_ups(ctx, out.set, issue, state_of(ctx, issue), ["one"])

    report = applier(ctx).apply(out.set)

    assert report.failed
    assert not [i for i in gh.issues.values() if i.title.startswith("Follow-ups")]
