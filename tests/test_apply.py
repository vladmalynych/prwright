"""The Applier write gate (README 3.6, R-APPLY-1..6, R22)."""

from __future__ import annotations

import subprocess
from datetime import UTC, datetime
from pathlib import Path

import pytest

from prwright.apply import Applier, deep_merge
from prwright.config import Config, OutputConfig, SecretsConfig
from prwright.context import RunContext
from prwright.errors import GateRejection
from prwright.git import GitRepo
from prwright.github.fake import FakeGitHub
from prwright.markers import BRIEF_MARKER, slice_marker
from prwright.neutralize import OutputNeutralizer
from prwright.proposals import (
    AddReaction,
    CloseIssue,
    CreateSlices,
    Dispatch,
    Noop,
    PostReportComment,
    ProjectLabels,
    ProposalSet,
    PushBranch,
    SliceSpec,
    UpsertBriefComment,
    UpsertStatusComment,
)
from prwright.secrets import SecretScanner
from prwright.state import Approval, BotState, Phase, Role, Validation

SECRET = "sk-live-0123456789abcdef"
NOW = datetime(2026, 12, 2, tzinfo=UTC)


@pytest.fixture
def gh() -> FakeGitHub:
    return FakeGitHub(owner="owner", bot_login="prwright[bot]")


@pytest.fixture
def ctx(gh: FakeGitHub, tmp_path: Path) -> RunContext:
    config = Config.model_validate({"schema_version": 1, "repository": {"owner": "owner"}})
    return RunContext(config=config, github=gh, repo="owner/repo", workdir=tmp_path, run_id=777)


def make_applier(ctx: RunContext, sleeps: list[float] | None = None, **kwargs: object) -> Applier:
    record = sleeps if sleeps is not None else []
    return Applier(
        ctx,
        scanner=SecretScanner([SECRET], SecretsConfig()),
        neutralizer=OutputNeutralizer(OutputConfig(), ctx.repo),
        sleep=record.append,
        **kwargs,  # type: ignore[arg-type]
    )


def pset(*proposals: object) -> ProposalSet:
    return ProposalSet.model_validate(
        {"step": "test", "target": {"issue": 1}, "proposals": list(proposals)}
    )


def dispatch(pid: str, *deps: str) -> dict[str, object]:
    return {
        "id": pid,
        "kind": "dispatch",
        "workflow": "agent-advance.yml",
        "inputs": {"target": "1"},
        "depends_on": list(deps),
    }


# --- validation before any write ------------------------------------------------------------


def test_kind_cap_rejects_the_whole_set(ctx: RunContext, gh: FakeGitHub) -> None:
    with pytest.raises(GateRejection, match="cap"):
        make_applier(ctx).apply(pset(dispatch("p1"), dispatch("p2"), dispatch("p3")))
    assert gh.dispatches == []


def test_duplicate_ids_are_rejected(ctx: RunContext) -> None:
    with pytest.raises(GateRejection, match="duplicate"):
        make_applier(ctx).apply(pset(dispatch("p1"), dispatch("p1")))


def test_missing_dependency_is_rejected(ctx: RunContext, gh: FakeGitHub) -> None:
    with pytest.raises(GateRejection, match="unknown proposal"):
        make_applier(ctx).apply(pset(dispatch("p1", "p9")))
    assert gh.dispatches == []


def test_cyclic_dependencies_are_rejected(ctx: RunContext, gh: FakeGitHub) -> None:
    with pytest.raises(GateRejection, match="cyclic"):
        make_applier(ctx).apply(pset(dispatch("p1", "p2"), dispatch("p2", "p1")))
    assert gh.dispatches == []


def test_unknown_workflow_and_protected_state_keys_are_rejected(ctx: RunContext) -> None:
    bad_workflow = Dispatch(id="p1", workflow="deploy.yml", inputs={})
    with pytest.raises(GateRejection, match="workflow"):
        make_applier(ctx).apply(pset(bad_workflow.model_dump()))
    bad_patch = UpsertStatusComment(id="p1", issue=1, state_patch={"revision": 0})
    with pytest.raises(GateRejection, match="protected"):
        make_applier(ctx).apply(pset(bad_patch.model_dump()))


# --- execution ------------------------------------------------------------------------------


def test_failed_proposal_skips_its_dependents(ctx: RunContext, gh: FakeGitHub) -> None:
    sleeps: list[float] = []
    proposals = pset(
        AddReaction(id="p1", comment_id=424242, content="eyes").model_dump(),  # no such comment
        dispatch("p2", "p1"),
        Noop(id="p3", reason="independent").model_dump(),
    )
    report = make_applier(ctx, sleeps).apply(proposals)
    assert list(report.failed) == ["p1"]
    assert report.skipped == ["p2"]
    assert report.done == ["p3"]
    assert gh.dispatches == []
    # No handler-level retry: re-running a write could duplicate it. Transient failures
    # are retried by the REST client and `GitRepo.push` instead (R-APPLY-6).
    assert sleeps == []


def test_dependency_order_is_respected(ctx: RunContext, gh: FakeGitHub) -> None:
    gh.seed_issue("Single")
    proposals = pset(
        dispatch("p2", "p1"),
        UpsertStatusComment(id="p1", issue=1, state_patch={"phase": "planning"}).model_dump(),
    )
    report = make_applier(ctx).apply(proposals)
    assert report.done == ["p1", "p2"]


def test_dry_run_renders_and_writes_nothing(
    ctx: RunContext, gh: FakeGitHub, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    issue = gh.seed_issue("Single")
    ctx.dry_run = True
    proposals = pset(
        PostReportComment(id="p1", issue=issue.number, body="hello").model_dump(),
        dispatch("p2", "p1"),
    )
    report = make_applier(ctx).apply(proposals)
    assert report.dry_run and report.done == []
    assert gh.comments == {} and gh.dispatches == []
    assert "### p1 · `post_report_comment`" in report.preview
    assert "### p2 · `dispatch` (after p1)" in report.preview
    assert summary.read_text() == report.preview


def test_secret_in_agent_text_rejects_the_set(ctx: RunContext, gh: FakeGitHub) -> None:
    issue = gh.seed_issue("Single")
    proposals = pset(
        dispatch("p1"),
        PostReportComment(id="p2", issue=issue.number, body=f"key is {SECRET}").model_dump(),
    )
    with pytest.raises(GateRejection, match="secret_detected"):
        make_applier(ctx).apply(proposals)
    assert gh.comments == {} and gh.dispatches == []


def test_brief_keeps_its_header_and_records_the_comment(ctx: RunContext, gh: FakeGitHub) -> None:
    issue = gh.seed_issue("Single")
    body = f"STATUS: plan:ready\n{BRIEF_MARKER}\n/ai-implement now, @someone"
    proposal = UpsertBriefComment(id="p1", issue=issue.number, body=body)
    make_applier(ctx).apply(pset(proposal.model_dump()))
    make_applier(ctx).apply(pset(proposal.model_dump()))  # second run PATCHes, never duplicates

    [comment] = [c for c in gh.comments_on(issue.number) if BRIEF_MARKER in c.body]
    assert comment.body.split("\n")[:2] == ["STATUS: plan:ready", BRIEF_MARKER]
    assert comment.body.split("\n")[2] == "\\/ai-implement now, `@someone`"
    loaded = ctx.store.load(issue.number)
    assert loaded is not None and loaded.state.brief is not None
    assert loaded.state.brief.comment_id == comment.id


def test_status_patch_deep_merges_and_projects_labels(ctx: RunContext, gh: FakeGitHub) -> None:
    issue = gh.seed_issue("Single", labels=["bug", "agent:running"])
    approval = {"by": "owner", "comment_id": 9, "at": NOW.isoformat()}
    proposals = pset(
        UpsertStatusComment(
            id="p1",
            issue=issue.number,
            state_patch={"approved": approval, "validation": {"rounds": 1}, "phase": "planning"},
        ).model_dump(),
        ProjectLabels(id="p2", issue=issue.number, depends_on=("p1",)).model_dump(),
    )
    report = make_applier(ctx).apply(proposals)
    assert report.ok
    loaded = ctx.store.load(issue.number)
    assert loaded is not None
    state = loaded.state
    assert state.approved is not None and state.phase == Phase.PLANNING
    assert state.validation.rounds == 1 and state.validation.fix_slices == []
    assert state.history[-1].to == "planning"
    assert set(gh.get_issue(issue.number).labels) == {"bug", "ai:approved"}


def test_partial_split_creates_only_the_missing_slice_r22(ctx: RunContext, gh: FakeGitHub) -> None:
    parent = gh.seed_issue("Parent")
    first = gh.create_issue("[1/3] One", f"Part 1\n{slice_marker(parent.number, 1, 3)}", "Task")
    second = gh.create_issue("[2/3] Two", f"Part 2\n{slice_marker(parent.number, 2, 3)}", "Task")
    gh.add_sub_issue(parent.number, first.id)
    gh.add_sub_issue(parent.number, second.id)
    gh.add_blocked_by(second.number, first.id)
    issues_before = set(gh.issues)

    specs = [SliceSpec(title=t, body=f"Do {t}") for t in ("One", "Two", "Three")]
    proposal = CreateSlices(id="p1", parent=parent.number, slices=tuple(specs), base_sha="a" * 40)
    report = make_applier(ctx).apply(pset(proposal.model_dump()))

    assert report.ok
    [third] = set(gh.issues) - issues_before
    created = gh.get_issue(third)
    assert created.title == "[3/3] Three" and created.type_name == "Task"
    assert created.body.startswith(f"Part 3 of 3 of #{parent.number} (Parent).\nDo Three")
    assert created.body.endswith(slice_marker(parent.number, 3, 3))
    assert gh.sub_issues[parent.number] == [first.number, second.number, third]
    assert gh.blocked_by == {second.number: [first.number], third: [second.number]}

    loaded = ctx.store.load(parent.number)
    assert loaded is not None
    assert loaded.state.role == Role.PARENT and loaded.state.split_base_sha == "a" * 40
    assert [s.issue for s in loaded.state.slices] == [first.number, second.number, third]


def test_full_split_spaces_creations(ctx: RunContext, gh: FakeGitHub) -> None:
    parent = gh.seed_issue("Parent")
    sleeps: list[float] = []
    specs = tuple(SliceSpec(title=t, body=t) for t in ("A", "B"))
    make_applier(ctx, sleeps).apply(
        pset(CreateSlices(id="p1", parent=parent.number, slices=specs).model_dump())
    )
    assert len(gh.sub_issues[parent.number]) == 2
    assert sleeps == [1.0]


def test_close_issue_requires_an_accept_verdict(ctx: RunContext, gh: FakeGitHub) -> None:
    parent = gh.seed_issue("Parent")
    state = BotState(
        issue=parent.number, role=Role.PARENT, approved=Approval(by="owner", comment_id=1, at=NOW)
    )
    ctx.store.save(state)
    close = pset(CloseIssue(id="p1", issue=parent.number).model_dump())

    report = make_applier(ctx).apply(close)
    assert "no accept verdict" in report.failed["p1"]
    assert gh.get_issue(parent.number).is_open

    loaded = ctx.store.load(parent.number)
    assert loaded is not None
    loaded.state.validation = Validation(last_verdict="accept")
    ctx.store.save(loaded.state)
    assert make_applier(ctx).apply(close).ok
    assert gh.get_issue(parent.number).state_reason == "completed"


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=repo, check=True, capture_output=True, text=True
    ).stdout.strip()


def test_stale_patch_is_a_publish_error_r3(ctx: RunContext, gh: FakeGitHub, tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "t")
    (repo / "a.txt").write_text("original\n")
    _git(repo, "add", "a.txt")
    _git(repo, "commit", "-q", "-m", "base")
    base = _git(repo, "rev-parse", "HEAD")
    patch_dir = tmp_path / "run"
    patch_dir.mkdir()
    (patch_dir / "patch.diff").write_text(
        "--- a/a.txt\n+++ b/a.txt\n@@ -1 +1 @@\n-something else\n+changed\n"
    )
    issue = gh.seed_issue("Single")
    push = PushBranch(
        id="p1",
        issue=issue.number,
        branch=f"agent/issue-{issue.number}",
        patch_file="patch.diff",
        base_sha=base,
        commit_message="Implement",
    )
    report = make_applier(ctx, git=GitRepo(repo), patch_dir=patch_dir).apply(
        pset(push.model_dump())
    )
    assert report.failed["p1"] == f"patch no longer applies on {base[:12]}"


def test_deep_merge_replaces_non_dicts() -> None:
    merged = deep_merge({"a": {"b": 1, "c": [1]}, "d": 1}, {"a": {"c": [2]}, "d": None})
    assert merged == {"a": {"b": 1, "c": [2]}, "d": None}
