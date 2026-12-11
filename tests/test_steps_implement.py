"""ImplementLoop (SPEC 6.4) and ImplementApply (SPEC 6.5): R5, R13, R18."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import pytest
from steps_fixtures import (
    BOT,
    all_of,
    check_cmd,
    git,
    kinds,
    make_config,
    make_ctx,
    make_repo,
    only,
    save_state,
    seed_brief,
)

from prwright.checks import CheckRunner
from prwright.engines.fake import FakeEngine, FakeStep
from prwright.gates import PatchGate
from prwright.git import GitRepo
from prwright.github.fake import FakeGitHub
from prwright.models import WorkflowRun
from prwright.secrets import SecretScanner
from prwright.state import Role, RunInfo, utcnow
from prwright.steps.artifacts import RunArtifacts
from prwright.steps.implement import (
    INCOMPLETE_NOTE,
    NO_PROGRESS_NOTE,
    ImplementApply,
    ImplementLoop,
)
from prwright.steps.support import load_state

GOOD = {"app.py": "def hello():\n    return 'hi'\n"}
GOOD_2 = {"app.py": "def hello():\n    return 'hi'  # tidy\n"}
BAD = {"app.py": "def hello():\n    return 'bye'\n"}
APPROVE = "VERDICT: approve\n- [PASS] AC-1: tests/test_app.py: test_hello"
SECRET = "sk-supersecretvalue-1234567890"


class Harness:
    """A repo, a fake GitHub with an issue and a brief, and the loop's collaborators."""

    def __init__(self, tmp_path: Path, **config: Any) -> None:
        self.tmp = tmp_path
        self.repo = make_repo(tmp_path / "repo")
        self.github = FakeGitHub(
            owner="owner", bot_login=BOT, default_branch_sha=git(self.repo, "rev-parse", "HEAD")
        )
        self.config = make_config(**config)
        self.ctx = make_ctx(self.config, self.github, self.repo)
        self.issue = self.github.seed_issue("Add a greeting", "Return hi.")
        seed_brief(self.github, self.ctx, self.issue.number)
        self.out = tmp_path / "out"

    def loop(self, *script: FakeStep, **kw: Any) -> tuple[Any, FakeEngine]:
        engine = FakeEngine(script)
        checks = CheckRunner(self.config.checks, self.repo, self.tmp / "logs")
        loop = ImplementLoop(self.ctx, engine, checks, GitRepo(self.repo))
        return loop.run(self.issue.number, self.out, **kw), engine

    def apply(self, scanner_values: list[str] | None = None, pr: int | None = None) -> Any:
        """Publish from a fresh clone, as the separate apply job would."""
        clone = self.tmp / f"apply-{len(list(self.tmp.iterdir()))}"
        git(self.tmp, "clone", "-q", str(self.repo), str(clone))
        ctx = make_ctx(self.config, self.github, clone)
        gate = PatchGate(self.config.protected_paths, self.config.deps, self.config.publish)
        scanner = SecretScanner(scanner_values or [], self.config.secrets)
        return ImplementApply(ctx, gate, scanner).apply(self.out, self.issue.number, pr)


@pytest.fixture
def h(tmp_path: Path) -> Harness:
    return Harness(tmp_path)


# --------------------------------------------------------------------------- loop


def test_happy_path_is_approved_with_a_full_checkpoint(h: Harness) -> None:
    record, engine = h.loop(FakeStep("Implemented hello.", edits=GOOD), FakeStep(APPROVE))

    assert (record.result, record.fixes_used, record.last_checks) == ("approved", 0, "passed")
    assert [r.phase for r in record.rounds] == ["developer", "checks", "reviewer"]
    assert record.checkpoint.interrupted is False
    assert "return 'hi'" in (h.out / "agent.patch").read_text()
    assert (h.out / "result.txt").read_text() == (
        "Result: approved\nFixes used: 0\nLast checks: passed\n"
    )
    assert (h.out / "report.md").read_text().startswith("Implemented hello.")
    context = engine.requests[0].attachments[0].read_text()
    assert context.startswith("# Issue: Add a greeting\n\nReturn hi.")
    assert "## Implementation brief" in context
    review = engine.requests[1].attachments[0].read_text()
    assert "## Staged diff" in review and "## Previous findings\nNone." in review
    assert "## Changes since previous review" not in review


def test_checks_fail_then_a_fix_round_passes(h: Harness) -> None:
    record, engine = h.loop(
        FakeStep("first try", edits=BAD), FakeStep("fixed", edits=GOOD), FakeStep(APPROVE)
    )

    assert (record.result, record.fixes_used) == ("approved", 1)
    assert [r.status for r in record.rounds if r.phase == "checks"] == ["failed", "passed"]
    fix = engine.requests[1]
    assert fix.prompt == h.config.prompts.fix_round
    text = fix.attachments[0].read_text()
    assert "## Files you changed so far\napp.py | " in text
    assert "## Feedback to fix" in text and "(exit 1)" in text


def test_a_fix_round_that_changes_nothing_stops_with_no_progress(h: Harness) -> None:
    record, _ = h.loop(FakeStep("first", edits=BAD), FakeStep("did nothing"))

    assert (record.result, record.reason) == ("needs-human", "no_progress")
    assert NO_PROGRESS_NOTE in (h.out / "report.md").read_text()


def test_malformed_reviewer_twice_needs_human(h: Harness) -> None:
    record, engine = h.loop(FakeStep("done", edits=GOOD), FakeStep("LGTM!"), FakeStep("Looks ok"))

    assert (record.result, record.reason) == ("needs-human", "reviewer_malformed")
    assert engine.requests[2].session == "fake-session-2"  # same reviewer session
    assert "Malformed reviewer verdict." in (h.out / "report.md").read_text()


def test_malformed_reviewer_repaired_once_is_accepted(h: Harness) -> None:
    record, _ = h.loop(FakeStep("done", edits=GOOD), FakeStep("LGTM!"), FakeStep(APPROVE))
    assert record.result == "approved"


def test_approve_with_must_is_treated_as_changes(h: Harness) -> None:
    """R13 / V-REV-4: a fix round is spent instead of handing a defect to the owner."""
    must = "VERDICT: approve\n- [MUST] app.py:2 wrong text\n  Fix: return 'hi' politely"
    record, engine = h.loop(
        FakeStep("done", edits=GOOD),
        FakeStep(must),
        FakeStep("polished", edits=GOOD_2),
        FakeStep(APPROVE),
    )

    assert (record.result, record.fixes_used) == ("approved", 1)
    first_review = next(r for r in record.rounds if r.phase == "reviewer")
    assert first_review.verdict == "changes" and first_review.violation
    assert "- [MUST] app.py:2 wrong text" in engine.requests[2].attachments[0].read_text()
    second_review = engine.requests[3].attachments[0].read_text()
    assert "## Changes since previous review" in second_review


def test_incomplete_developer_goes_to_checks_not_error(h: Harness) -> None:
    """R5: a step-limit stop is feedback, not an error."""
    record, _ = h.loop(FakeStep("partial", status="incomplete", edits=GOOD), FakeStep(APPROVE))

    assert record.result == "approved"
    assert INCOMPLETE_NOTE in record.notes


def test_failed_developer_ends_in_error(h: Harness) -> None:
    record, _ = h.loop(FakeStep("boom", status="failed"))
    assert (record.result, record.reason) == ("error", "developer_failed")


def test_fix_cap_stops_with_needs_human(h: Harness) -> None:
    record, _ = h.loop(FakeStep("first", edits=BAD), max_fixes=0)
    assert (record.result, record.reason, record.last_checks) == (
        "needs-human",
        "max_fixes",
        "failed",
    )


# --------------------------------------------------------------------------- apply


def test_apply_approved_run_pushes_and_opens_a_ready_pr(h: Harness) -> None:
    h.loop(FakeStep("Implemented hello.", edits=GOOD), FakeStep(APPROVE))

    proposals = h.apply()

    push = only(proposals, "push_branch")
    assert push.branch == f"agent/issue-{h.issue.number}"
    assert push.patch_file == "agent.patch"
    assert push.base_sha == h.github.default_branch_sha
    assert push.commit_message.startswith(f"Implement #{h.issue.number}\n\nWorkflow-Run: ")
    pr = only(proposals, "open_pr")
    assert (pr.title, pr.draft, pr.depends_on) == ("Add a greeting", False, (push.id,))
    assert pr.labels == ("agent:ready-for-human",)
    assert pr.body.startswith(f"Closes #{h.issue.number}\n")
    status = only(proposals, "upsert_status_comment")
    assert status.state_patch["phase"] == "pr-open"
    assert status.state_patch["run"]["result"] == "approved"
    assert "project_labels" in kinds(proposals)
    assert RunArtifacts(h.out).read_run().gates is not None


def test_apply_needs_human_run_opens_a_draft(h: Harness) -> None:
    h.loop(FakeStep("first", edits=BAD), max_fixes=0)
    pr = only(h.apply(), "open_pr")
    assert pr.draft is True
    assert pr.labels == ("agent:needs-human",)


def test_apply_with_a_protected_path_halts_and_publishes_no_code(h: Harness) -> None:
    edits = {**GOOD, ".github/workflows/evil.yml": "on: push\n"}
    h.loop(FakeStep("done", edits=edits), FakeStep(APPROVE))

    proposals = h.apply()

    assert kinds(proposals) == ["upsert_status_comment", "project_labels"]
    status = only(proposals, "upsert_status_comment")
    assert status.state_patch["halted"]["reason"] == "protected_path"
    assert ".github/workflows/evil.yml" in status.state_patch["halted"]["detail"]


def test_a_secret_in_the_report_fails_closed(h: Harness) -> None:
    """R18: nothing derived from agent text is posted."""
    h.loop(FakeStep(f"I used {SECRET} to test", edits=GOOD), FakeStep(APPROVE))

    proposals = h.apply(scanner_values=[SECRET])

    assert kinds(proposals) == ["upsert_status_comment", "project_labels"]
    status = only(proposals, "upsert_status_comment")
    assert status.status_line == "failed: secret_detected"
    assert status.state_patch["halted"]["reason"] == "secret_detected"
    assert "supersecret" not in proposals.model_dump_json()


def test_apply_empty_patch_posts_the_report_on_the_issue(tmp_path: Path) -> None:
    h = Harness(tmp_path, checks={"commands": [check_cmd("pass")]})
    h.loop(FakeStep("Nothing to change."), FakeStep(APPROVE))

    proposals = h.apply()

    report = only(proposals, "post_report_comment")
    assert report.issue == h.issue.number
    assert "> Nothing to change." in report.body
    assert only(proposals, "upsert_status_comment").state_patch["run"]["result"] == "needs-human"
    assert "push_branch" not in kinds(proposals)


def test_slice_publish_advances_its_parent(h: Harness) -> None:
    parent = h.github.seed_issue("Planner")
    h.github.add_sub_issue(parent.number, h.issue.id)
    save_state(h.ctx, parent.number, Role.PARENT, approved=True)
    h.loop(FakeStep("done", edits=GOOD), FakeStep(APPROVE))

    proposals = h.apply()

    assert only(proposals, "dispatch").inputs == {"target": str(parent.number)}


def test_ai_fix_run_and_apply_update_the_existing_pr(h: Harness) -> None:
    head = git(h.repo, "rev-parse", "HEAD")
    pr = h.github.seed_pr(
        f"agent/issue-{h.issue.number}", head_sha=head, draft=True, body="old body"
    )
    request = h.github.seed_comment(pr.number, "/ai-fix please say hi")

    record, engine = h.loop(
        FakeStep("Said hi.", edits=GOOD),
        FakeStep(APPROVE),
        pr=pr.number,
        request_comment=request.id,
    )

    assert (record.result, record.fixes_used, record.target.kind) == ("approved", 1, "fix")
    assert engine.requests[0].prompt == h.config.prompts.owner_fix
    request_file = engine.requests[0].attachments[1].read_text()
    assert request_file.startswith("## Owner request\nplease say hi\n\n## Previous agent report\n")
    assert "old body" in request_file

    proposals = h.apply(pr=pr.number)
    push = only(proposals, "push_branch")
    assert push.is_fix and push.base_sha == head
    assert push.commit_message.startswith(f"Apply /ai-fix on #{pr.number}")
    report = only(proposals, "post_report_comment")
    assert report.issue == pr.number
    assert f"<!-- prwright:report v1 pr={pr.number} run=42 -->" in report.body
    assert only(proposals, "update_pr").pr == pr.number
    assert only(proposals, "mark_ready").pr == pr.number
    assert all_of(proposals, "open_pr") == []


def _ci_run(h: Harness, pr: Any, *, head_sha: str, conclusion: str = "failure") -> WorkflowRun:
    run = WorkflowRun(
        id=77,
        name="CI",
        event="pull_request",
        head_branch=pr.head_branch,
        head_sha=head_sha,
        status="completed",
        conclusion=conclusion,
        attempt=2,
        url="https://github.com/owner/repo/actions/runs/77",
    )
    h.github.seed_workflow_run(run, logs=[("Check code", "setup\n" * 400 + "FAILED test_hello")])
    return run


def test_ci_fix_run_gives_the_developer_the_failed_job_log(h: Harness) -> None:
    head = git(h.repo, "rev-parse", "HEAD")
    pr = h.github.seed_pr(f"agent/issue-{h.issue.number}", head_sha=head, draft=False)
    run = _ci_run(h, pr, head_sha=head)

    record, engine = h.loop(
        FakeStep("Fixed the test.", edits=GOOD), FakeStep(APPROVE), pr=pr.number, ci_run=run.id
    )

    assert (record.result, record.fixes_used, record.target.kind) == ("approved", 1, "fix")
    assert engine.requests[0].prompt == h.config.prompts.ci_fix
    request = engine.requests[0].attachments[1].read_text()
    assert request.startswith("## CI failure\nCI run https://github.com/owner/repo/actions/runs/77")
    assert "### Check code" in request and "FAILED test_hello" in request
    assert request.count("setup") < 160  # only the configured tail of the log


@pytest.mark.parametrize(
    ("head_sha", "conclusion", "problem"),
    [("f" * 40, "failure", "not on the current head"), (None, "success", "did not fail")],
)
def test_ci_fix_refuses_a_run_that_does_not_match_the_pr(
    h: Harness, head_sha: str | None, conclusion: str, problem: str
) -> None:
    head = git(h.repo, "rev-parse", "HEAD")
    pr = h.github.seed_pr(f"agent/issue-{h.issue.number}", head_sha=head, draft=False)
    run = _ci_run(h, pr, head_sha=head_sha or head, conclusion=conclusion)

    record, engine = h.loop(pr=pr.number, ci_run=run.id)

    assert record.result == "error" and record.reason.startswith("ci_guard: ")
    assert problem in record.reason
    assert engine.requests == []


def test_a_fix_the_reviewer_does_not_approve_turns_a_ready_pr_into_a_draft(h: Harness) -> None:
    head = git(h.repo, "rev-parse", "HEAD")
    pr = h.github.seed_pr(f"agent/issue-{h.issue.number}", head_sha=head, draft=False)
    request = h.github.seed_comment(pr.number, "/ai-fix say bye")
    h.loop(
        FakeStep("Said bye.", edits=BAD),
        FakeStep("VERDICT: changes\n- [MUST] say hi"),
        pr=pr.number,
        request_comment=request.id,
        max_fixes=1,
    )

    proposals = h.apply(pr=pr.number)

    assert only(proposals, "convert_to_draft").pr == pr.number
    assert all_of(proposals, "mark_ready") == []


def test_an_approval_must_prove_each_criterion_and_the_pr_lists_them(h: Harness) -> None:
    record, engine = h.loop(
        FakeStep("done", edits=GOOD), FakeStep("VERDICT: approve"), FakeStep(APPROVE)
    )

    assert record.result == "approved"
    assert "missing AC-1" in engine.requests[2].prompt  # the repair names what is missing
    assert [(c.id, c.evidence) for c in record.acceptance] == [
        ("AC-1", "tests/test_app.py: test_hello")
    ]

    proposals = h.apply()
    body = only(proposals, "open_pr").body
    assert '### Acceptance criteria\n- [x] AC-1: hello() returns "hi". — tests/test_app.py' in body
    status = next(p for p in all_of(proposals, "upsert_status_comment") if "pr" in p.state_patch)
    assert status.state_patch["pr"]["passed"] == ["AC-1"]


def test_the_pr_state_keeps_the_follow_ups_within_the_state_budget(h: Harness) -> None:
    long = "x" * 3000
    h.loop(
        FakeStep("done", edits=GOOD),
        FakeStep(
            f"{APPROVE}\n- [FOLLOW-UP] name it greet\n- [FOLLOW-UP] {long}\n- [FOLLOW-UP] {long}"
        ),
    )

    proposals = h.apply()
    status = next(p for p in all_of(proposals, "upsert_status_comment") if "pr" in p.state_patch)
    assert status.state_patch["pr"]["follow_ups"] == [
        "- [FOLLOW-UP] name it greet",
        f"- [FOLLOW-UP] {long}",
    ]


def test_an_unproved_approval_after_the_repair_needs_a_human(h: Harness) -> None:
    record, _ = h.loop(
        FakeStep("done", edits=GOOD), FakeStep("VERDICT: approve"), FakeStep("VERDICT: approve")
    )

    assert (record.result, record.reason) == ("needs-human", "reviewer_malformed")
    assert record.acceptance == []


# --- master moved during the build ---------------------------------------------------------


def move_master(h: Harness, files: dict[str, str]) -> str:
    """Drop the build's tree, then merge another change into master, as CI would."""
    git(h.repo, "reset", "-q", "--hard")
    for name, text in files.items():
        (h.repo / name).write_text(text)
    git(h.repo, "add", "-A")
    git(h.repo, "commit", "-qm", "another PR")
    h.github.default_branch_sha = git(h.repo, "rev-parse", "HEAD")
    return h.github.default_branch_sha


def test_an_unrelated_change_on_master_still_publishes(h: Harness) -> None:
    h.loop(FakeStep("done", edits=GOOD), FakeStep(APPROVE))
    master = move_master(h, {"README.md": "other work\n"})

    proposals = h.apply()

    assert only(proposals, "push_branch").base_sha == master
    assert "dispatch" not in kinds(proposals)


def test_a_conflicting_master_rebuilds_the_slice_once(h: Harness) -> None:
    h.loop(FakeStep("done", edits=GOOD), FakeStep(APPROVE))
    move_master(h, {"app.py": "def hello():\n    return 'hey'\n"})

    proposals = h.apply()

    assert all_of(proposals, "push_branch") == [] and all_of(proposals, "open_pr") == []
    status = next(p for p in all_of(proposals, "upsert_status_comment") if "run" in p.state_patch)
    assert status.state_patch["run"]["attempt"] == 2
    assert status.state_patch["run"]["result"] is None
    assert "rebuilding" in status.status_line
    dispatch = only(proposals, "dispatch")
    assert (dispatch.workflow, dispatch.inputs) == (
        "agent-implement.yml",
        {"issue": str(h.issue.number)},
    )


def test_a_rebuild_that_conflicts_again_halts(h: Harness) -> None:
    state = load_state(h.ctx, h.issue.number)
    state.run = RunInfo(kind="implement", run_id=0, attempt=2, started_at=utcnow())
    h.ctx.store.save(state, expected_revision=state.revision)
    h.loop(FakeStep("done", edits=GOOD), FakeStep(APPROVE))
    move_master(h, {"app.py": "def hello():\n    return 'hey'\n"})

    proposals = h.apply()

    assert "dispatch" not in kinds(proposals)
    halt = next(p for p in all_of(proposals, "upsert_status_comment") if "halted" in p.state_patch)
    assert halt.state_patch["halted"]["reason"] == "publish_failed"


def test_the_push_merges_three_way_around_nearby_changes(tmp_path: Path) -> None:
    repo = tmp_path / "r"
    repo.mkdir()
    lines = [f"line {i}\n" for i in range(1, 13)]
    (repo / "f.txt").write_text("".join(lines))
    git(repo, "init", "-q")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "base")
    (repo / "f.txt").write_text("".join([*lines[:9], "line 10 by the agent\n", *lines[10:]]))
    git(repo, "add", "-A")
    patch = tmp_path / "agent.patch"
    patch.write_bytes(GitRepo(repo).staged_patch())
    git(repo, "reset", "-q", "--hard")
    (repo / "f.txt").write_text("".join([*lines[:6], "line 7 on master\n", *lines[7:]]))
    git(repo, "commit", "-qam", "master moved")

    assert subprocess.run(["git", "apply", "--check", str(patch)], cwd=repo).returncode != 0
    assert GitRepo(repo).apply_patch(patch)
    text = (repo / "f.txt").read_text()
    assert "line 7 on master" in text and "line 10 by the agent" in text
