"""BriefStep run/apply (README 5.2-5.5, 6.2)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from steps_fixtures import (
    BOT,
    NEEDS_INFO_BRIEF,
    READY_BRIEF,
    SPLIT_BRIEF,
    all_of,
    kinds,
    make_config,
    make_ctx,
    make_repo,
    only,
    save_state,
    seed_brief,
)

from prwright.engines.fake import FakeEngine, FakeStep
from prwright.github.fake import FakeGitHub
from prwright.markers import BRIEF_MARKER
from prwright.state import Role
from prwright.steps.artifacts import RunArtifacts
from prwright.steps.brief import BriefStep


@pytest.fixture
def github() -> FakeGitHub:
    return FakeGitHub(owner="owner", bot_login=BOT)


@pytest.fixture
def ctx(tmp_path: Path, github: FakeGitHub):  # type: ignore[no-untyped-def]
    return make_ctx(make_config(), github, make_repo(tmp_path / "repo"))


def run_brief(ctx, tmp_path: Path, issue: int, *outputs: str):  # type: ignore[no-untyped-def]
    engine = FakeEngine([FakeStep(text) for text in outputs])
    step = BriefStep(ctx, engine)
    out = tmp_path / "out"
    record = step.run(issue, out)
    return step, engine, record, out


def test_run_builds_issue_json_with_owner_comments_only(ctx, github, tmp_path) -> None:
    issue = github.seed_issue("Greeting", "Please add <!-- hidden --> a greeting.")
    github.seed_comment(issue.number, "Use 'hi'.")
    github.seed_comment(issue.number, "Drive-by idea", author="stranger", author_association="NONE")
    github.create_comment(issue.number, "<!-- prwright:status v1 -->\nbot")

    _, engine, record, out = run_brief(ctx, tmp_path, issue.number, READY_BRIEF)

    context = json.loads((out / "inputs" / "issue.json").read_text())
    assert context["body"] == "Please add  a greeting."
    assert [c["body"] for c in context["comments"]] == ["Use 'hi'."]
    assert context["parent"] is None
    assert record.result == "ok"
    assert record.sanitizer.html_comments == 1
    assert record.sanitizer.dropped_comments == 2
    sha = record.base_sha
    assert engine.requests[0].prompt == (
        "Prepare the implementation brief for the attached untrusted issue context. "
        f"Base commit SHA: {sha}. Repository URL: https://github.com/owner/repo."
    )
    assert (out / "brief.md").read_text() == READY_BRIEF


def test_run_repairs_a_contract_violation_in_the_same_session(ctx, github, tmp_path) -> None:
    issue = github.seed_issue("Greeting")
    _, engine, record, out = run_brief(ctx, tmp_path, issue.number, "Here you go!", READY_BRIEF)

    assert record.result == "ok"
    assert len(engine.requests) == 2
    assert engine.requests[1].session == "fake-session-1"
    assert "V-BRIEF-1" in engine.requests[1].prompt
    assert (out / "brief.md").read_text() == READY_BRIEF


def test_run_gives_up_after_one_repair(ctx, github, tmp_path) -> None:
    issue = github.seed_issue("Greeting")
    step, _, record, out = run_brief(ctx, tmp_path, issue.number, "nope", "still nope")
    assert record.result == "error"
    assert record.reason == "contract_violation"

    proposals = step.apply(out)
    halt = only(proposals, "upsert_status_comment")
    assert halt.state_patch["halted"]["reason"] == "contract_violation"
    assert "upsert_brief_comment" not in kinds(proposals)


def test_apply_ready_unapproved_posts_brief_without_dispatch(ctx, github, tmp_path) -> None:
    issue = github.seed_issue("Greeting")
    step, _, _, out = run_brief(ctx, tmp_path, issue.number, READY_BRIEF)

    proposals = step.apply(out)

    assert kinds(proposals) == ["upsert_brief_comment", "upsert_status_comment", "project_labels"]
    brief = only(proposals, "upsert_brief_comment")
    assert brief.body.split("\n")[1] == BRIEF_MARKER
    status = only(proposals, "upsert_status_comment")
    assert status.state_patch["phase"] == "planned"
    assert status.state_patch["brief"]["status"] == "plan:ready"
    assert status.depends_on == (brief.id,)


def test_apply_ready_approved_dispatches_advance(ctx, github, tmp_path) -> None:
    issue = github.seed_issue("Greeting")
    save_state(ctx, issue.number, approved=True)
    step, _, _, out = run_brief(ctx, tmp_path, issue.number, READY_BRIEF)

    dispatch = only(step.apply(out), "dispatch")
    assert dispatch.workflow == "agent-advance.yml"
    assert dispatch.inputs == {"target": str(issue.number)}


def test_apply_needs_info_in_approved_single_halts_it(ctx, github, tmp_path) -> None:
    issue = github.seed_issue("Greeting")
    save_state(ctx, issue.number, approved=True)
    step, _, _, out = run_brief(ctx, tmp_path, issue.number, NEEDS_INFO_BRIEF)

    proposals = step.apply(out)

    status = only(proposals, "upsert_status_comment")
    assert status.state_patch["halted"]["reason"] == "needs_info"
    assert status.state_patch["phase"] == "halted"
    assert "dispatch" not in kinds(proposals)


def test_apply_split_creates_slices_and_dispatches_when_approved(ctx, github, tmp_path) -> None:
    issue = github.seed_issue("Planner")
    save_state(ctx, issue.number, approved=True)
    step, _, _, out = run_brief(ctx, tmp_path, issue.number, SPLIT_BRIEF)

    proposals = step.apply(out)

    slices = only(proposals, "create_slices")
    # The Applier adds the [k/N] prefix, the "Part k of N" header and the marker (README 5.5).
    assert [s.title for s in slices.slices] == ["Add the model", "Show the list"]
    assert slices.slices[0].body == "Create the model.\n- it stores tasks"
    status = only(proposals, "upsert_status_comment")
    assert status.state_patch["role"] == "parent"
    assert status.state_patch["phase"] == "planning"
    assert status.state_patch["split_base_sha"]
    assert only(proposals, "dispatch").depends_on[0] == slices.id


def test_apply_slice_ready_advances_the_approved_parent(ctx, github, tmp_path) -> None:
    parent = github.seed_issue("Planner")
    child = github.seed_issue("[1/2] Add the model")
    github.add_sub_issue(parent.number, child.id)
    seed_brief(github, ctx, parent.number, SPLIT_BRIEF, Role.PARENT, approved=True)

    step, engine, _, out = run_brief(ctx, tmp_path, child.number, READY_BRIEF)
    context = json.loads((out / "inputs" / "issue.json").read_text())
    assert context["parent"]["number"] == parent.number
    assert "## Split plan" in context["parent"]["brief"]

    proposals = step.apply(out)
    assert only(proposals, "dispatch").inputs == {"target": str(parent.number)}
    assert only(proposals, "upsert_status_comment").state_patch["role"] == "slice"
    assert len(engine.requests) == 1


def test_apply_slice_needs_info_halts_the_parent(ctx, github, tmp_path) -> None:
    parent = github.seed_issue("Planner")
    child = github.seed_issue("[1/2] Add the model")
    github.add_sub_issue(parent.number, child.id)
    save_state(ctx, parent.number, Role.PARENT, approved=True)
    step, _, _, out = run_brief(ctx, tmp_path, child.number, NEEDS_INFO_BRIEF)

    proposals = step.apply(out)

    statuses = all_of(proposals, "upsert_status_comment")
    assert [s.issue for s in statuses] == [child.number, parent.number]
    assert "halted" not in statuses[0].state_patch
    assert statuses[1].state_patch["halted"]["reason"] == "needs_info"
    assert {p.issue for p in all_of(proposals, "project_labels")} == {child.number, parent.number}


def test_split_on_a_slice_halts_the_parent_with_contract_violation(ctx, github, tmp_path) -> None:
    parent = github.seed_issue("Planner")
    child = github.seed_issue("[1/2] Add the model")
    github.add_sub_issue(parent.number, child.id)
    save_state(ctx, parent.number, Role.PARENT, approved=True)
    step, engine, record, out = run_brief(ctx, tmp_path, child.number, SPLIT_BRIEF, SPLIT_BRIEF)
    assert record.reason == "contract_violation"
    assert len(engine.requests) == 2

    proposals = step.apply(out)
    halt = [p for p in all_of(proposals, "upsert_status_comment") if p.issue == parent.number]
    assert halt[0].state_patch["halted"]["reason"] == "contract_violation"
    assert "create_slices" not in kinds(proposals)


def test_apply_revalidates_a_tampered_brief(ctx, github, tmp_path) -> None:
    issue = github.seed_issue("Greeting")
    step, _, _, out = run_brief(ctx, tmp_path, issue.number, READY_BRIEF)
    RunArtifacts(out).write_text("brief.md", "STATUS: plan:ready\nnot a brief\n")

    halt = only(step.apply(out), "upsert_status_comment")
    assert halt.state_patch["halted"]["reason"] == "contract_violation"


def test_run_repairs_a_brief_that_leaves_an_issue_criterion_uncovered(
    ctx, github, tmp_path
) -> None:
    issue = github.seed_issue("Greeting", "### Acceptance criteria\n- [ ] hi\n- [ ] in one call\n")
    ac = '- [ ] AC-1: hello() returns "hi".'
    covered = READY_BRIEF.replace(ac, f"{ac} (issue 1, 2)")
    assert covered != READY_BRIEF

    _, engine, record, out = run_brief(ctx, tmp_path, issue.number, READY_BRIEF, covered)

    assert record.result == "ok"
    assert "no AC covers 1, 2" in engine.requests[1].prompt
    assert "V-BRIEF-8" in engine.requests[1].prompt
    assert (out / "brief.md").read_text() == covered
