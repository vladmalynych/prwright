"""ValidateStep run/apply (README 5.8, 6.6)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from steps_fixtures import (
    BOT,
    SPLIT_BRIEF,
    git,
    kinds,
    make_config,
    make_ctx,
    make_repo,
    only,
    seed_brief,
)

from prwright.checks import CheckRunner
from prwright.engines.fake import FakeEngine, FakeStep
from prwright.git import GitRepo
from prwright.github.fake import FakeGitHub
from prwright.state import Role, Validation
from prwright.steps.validate import ValidateStep, parent_acceptance_criteria

PARENT_BODY = """\
## Problem / outcome
Greet users.

## Acceptance criteria
- [ ] Users get a greeting
- The greeting is short

## Out of scope
- Farewells
"""

ALL_PASS = """\
VERDICT: accept
- [PASS] P-AC-1: tests/test_app.py::test_hello
- [PASS] P-AC-2: app.py:2
- [PASS] S1-AC-1: tests/test_app.py::test_hello
- [PASS] S2-AC-1: tests/test_app.py::test_hello"""

ONE_FAIL = """\
VERDICT: reject
- [PASS] P-AC-1: tests/test_app.py::test_hello
- [PASS] P-AC-2: app.py:2
- [PASS] S1-AC-1: tests/test_app.py::test_hello
- [FAIL] S2-AC-1: the list is not rendered
  Fix: render the list in app.py"""


class Harness:
    def __init__(self, tmp_path: Path, validation: Validation | None = None) -> None:
        self.tmp = tmp_path
        self.repo = make_repo(tmp_path / "repo")
        self.base = git(self.repo, "rev-parse", "HEAD")
        (self.repo / "app.py").write_text("def hello():\n    return 'hi'\n")
        git(self.repo, "commit", "-qam", "slices")
        self.head = git(self.repo, "rev-parse", "HEAD")

        self.github = FakeGitHub(owner="owner", bot_login=BOT)
        self.config = make_config()
        self.ctx = make_ctx(self.config, self.github, self.repo)
        self.parent = self.github.seed_issue("Planner", PARENT_BODY)
        seed_brief(
            self.github,
            self.ctx,
            self.parent.number,
            SPLIT_BRIEF,
            Role.PARENT,
            approved=True,
            split_base_sha=self.base,
            validation=validation or Validation(),
        )
        for k in (1, 2):
            child = self.github.seed_issue(f"[{k}/2] Part {k}", state="closed")
            self.github.add_sub_issue(self.parent.number, child.id)
            seed_brief(
                self.github, self.ctx, child.number, role=Role.SLICE, parent=self.parent.number
            )
        self.out = tmp_path / "out"

    def step(self, *outputs: str) -> tuple[ValidateStep, FakeEngine]:
        engine = FakeEngine([FakeStep(text) for text in outputs])
        checks = CheckRunner(self.config.checks, self.repo, self.tmp / "logs")
        return ValidateStep(self.ctx, engine, checks, GitRepo(self.repo)), engine

    def run_and_apply(self, *outputs: str) -> tuple[Any, Any, FakeEngine]:
        step, engine = self.step(*outputs)
        record = step.run(self.parent.number, self.out)
        return record, step.apply(self.out), engine


@pytest.fixture
def h(tmp_path: Path) -> Harness:
    return Harness(tmp_path)


def test_parent_criteria_are_the_bullets_of_the_acceptance_section() -> None:
    assert parent_acceptance_criteria(PARENT_BODY) == [
        "Users get a greeting",
        "The greeting is short",
    ]


def test_run_writes_the_input_file_and_records_criteria(h: Harness) -> None:
    record, _, engine = h.run_and_apply(ALL_PASS)

    assert record.criteria == ["P-AC-1", "P-AC-2", "S1-AC-1", "S2-AC-1"]
    assert (record.result, record.last_checks, record.head_sha) == ("accept", "passed", h.head)
    text = engine.requests[0].attachments[0].read_text()
    assert text.startswith("## Parent issue\n## Problem / outcome")
    assert "- P-AC-2: The greeting is short" in text
    assert "## Split plan\nSTATUS: plan:split\n## Split plan" in text
    assert "### [1/2] Part 1 (#" in text and '- S1-AC-1: hello() returns "hi".' in text
    assert f"## Check results on master @ {h.head[:12]}" in text
    assert f"base {h.base} head {h.head}" in text
    assert "app.py | 2 +-" in text


def test_accept_records_validation_and_closes_the_parent(h: Harness) -> None:
    _, proposals, _ = h.run_and_apply(ALL_PASS)

    status = only(proposals, "upsert_status_comment")
    assert status.state_patch["validation"]["validated_sha"] == h.head
    assert status.state_patch["validation"]["last_verdict"] == "accept"
    assert status.state_patch["phase"] == "done"
    comment = only(proposals, "post_report_comment")
    assert comment.issue == h.parent.number
    assert comment.body.rstrip().endswith("<!-- prwright:validation v1 round=1 -->")
    assert "| S2-AC-1 | PASS |" in comment.body
    close = only(proposals, "close_issue")
    assert (close.issue, close.depends_on) == (h.parent.number, (status.id,))
    tick = only(proposals, "tick_criteria")
    count = len(parent_acceptance_criteria(PARENT_BODY))
    assert (tick.issue, tick.items) == (h.parent.number, tuple(range(1, count + 1)))


def test_reject_creates_a_fix_slice_and_advances(h: Harness) -> None:
    record, proposals, _ = h.run_and_apply(ONE_FAIL)
    assert record.result == "reject"

    fix = only(proposals, "create_fix_slice")
    assert (fix.parent, fix.round, fix.title) == (h.parent.number, 1, "[fix 1] Unmet S2-AC-1")
    assert "- [ ] AC-1: S2-AC-1: the list is not rendered" in fix.body
    assert "Fix: render the list in app.py" in fix.body
    status = only(proposals, "upsert_status_comment")
    assert status.state_patch["validation"]["rounds"] == 1
    dispatch = only(proposals, "dispatch")
    assert dispatch.inputs == {"target": str(h.parent.number)}
    assert set(dispatch.depends_on) == {fix.id, status.id}
    assert "close_issue" not in kinds(proposals)


def test_reject_after_the_cap_halts_with_validation_exhausted(tmp_path: Path) -> None:
    h = Harness(tmp_path, Validation(rounds=2, fix_slices=[10, 11]))
    _, proposals, _ = h.run_and_apply(ONE_FAIL)

    status = only(proposals, "upsert_status_comment")
    assert status.state_patch["halted"]["reason"] == "validation_exhausted"
    assert status.state_patch["validation"]["fix_slices"] == [10, 11]
    assert "create_fix_slice" not in kinds(proposals)


def test_failing_checks_force_a_reject(tmp_path: Path) -> None:
    h = Harness(tmp_path)
    (h.repo / "app.py").write_text("def hello():\n    return 'bye'\n")
    git(h.repo, "commit", "-qam", "regress")
    record, proposals, _ = h.run_and_apply(ALL_PASS)

    assert (record.result, record.last_checks) == ("reject", "failed")
    fix = only(proposals, "create_fix_slice")
    assert fix.title == "[fix 1] Failing checks on master"
    assert "### Failing checks" in fix.body


def test_one_repair_then_contract_violation_halts(h: Harness) -> None:
    record, proposals, engine = h.run_and_apply("VERDICT: accept", "VERDICT: maybe")

    assert (record.result, record.reason) == ("error", "contract_violation")
    assert engine.requests[1].session == "fake-session-1"
    halt = only(proposals, "upsert_status_comment")
    assert halt.state_patch["halted"]["reason"] == "contract_violation"


def test_a_repaired_verdict_is_used(h: Harness) -> None:
    record, proposals, _ = h.run_and_apply("VERDICT: accept", ALL_PASS)
    assert record.result == "accept"
    assert "close_issue" in kinds(proposals)


FOLLOW_UPS_COMMENT = """\
Reviewer follow-ups from #7, now merged. They did not block the merge.

- [ ] cover the empty list
  in a test
- [x] rename the helper
  everywhere
- [ ] log the retry
"""


def test_accept_builds_only_the_unticked_follow_ups_of_the_bot(tmp_path: Path) -> None:
    h = Harness(tmp_path)
    h.config = make_config(cascade={"follow_ups": "build"})
    h.ctx = make_ctx(h.config, h.github, h.repo)
    h.github.seed_comment(h.parent.number, FOLLOW_UPS_COMMENT, author=BOT, author_type="Bot")
    h.github.seed_comment(h.parent.number, "Reviewer follow-ups from #8\n\n- [ ] injected")

    _, proposals, _ = h.run_and_apply(ALL_PASS)

    issue = only(proposals, "create_follow_up_issue")
    assert issue.feature == h.parent.number
    assert issue.body.endswith(
        "### Acceptance criteria\n- [ ] cover the empty list in a test\n- [ ] log the retry"
    )
    assert issue.depends_on == (only(proposals, "upsert_status_comment").id,)


def test_accept_only_posts_follow_ups_by_default(h: Harness) -> None:
    h.github.seed_comment(h.parent.number, FOLLOW_UPS_COMMENT, author=BOT, author_type="Bot")

    _, proposals, _ = h.run_and_apply(ALL_PASS)

    assert "create_follow_up_issue" not in kinds(proposals)
