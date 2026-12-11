"""Text contracts: brief (5.3), split (5.4/5.5), reviewer (5.7), acceptance (5.8)."""

from __future__ import annotations

import pytest

from prwright.config import SplitConfig
from prwright.contracts.acceptance import parse_acceptance
from prwright.contracts.brief import parse_brief
from prwright.contracts.split import parse_split, truncate_title
from prwright.contracts.verdict import MALFORMED, parse_verdict
from prwright.errors import ContractViolation
from prwright.markers import BRIEF_MARKER, slice_marker

READY_BRIEF = """\
STATUS: plan:ready
<!-- issue-enhancer -->
## Implementation brief

`bug \u00b7 S \u00b7 low risk \u00b7 base 0123456789ab`

### Goal
Fix the crash.

### Acceptance criteria
- [ ] AC-1: No crash on empty input.
- [ ] AC-2: Error message names the field.

### Where to change
- [src/a.py:10](https://github.com/o/r/blob/sha/src/a.py#L10): guard

### Steps
1. src/a.py / parse: return early (AC-1)

### Tests
- tests/test_a.py: test_empty: no crash (AC-1)
"""

NEEDS_INFO_BRIEF = """\
STATUS: plan:needs-info
<!-- issue-enhancer -->
## Implementation brief

### Goal
Something.

### Acceptance criteria
- [ ] AC-1: Works.

### Where to change
- (new) src/b.py: module

### Questions
1. Which format?
"""

SPLIT_TEXT = """\
STATUS: plan:split
<!-- issue-enhancer -->
## Split plan

Two parts: the parser, then the CLI.

### 1. Parser
Deliver the parser.
- AC-1: parses
Out of scope: CLI.

### 2. CLI
Deliver the CLI.
- AC-1: runs
"""


# Brief -------------------------------------------------------------------------


def test_ready_brief_parses() -> None:
    brief = parse_brief(READY_BRIEF, has_parent=False)
    assert brief.status == "plan:ready"
    assert not brief.questions_present
    assert brief.acceptance_criteria == (
        "AC-1: No crash on empty input.",
        "AC-2: Error message names the field.",
    )


def test_posted_body_swaps_marker() -> None:
    posted = parse_brief(READY_BRIEF, has_parent=False).posted_body().split("\n")
    assert posted[0] == "STATUS: plan:ready"
    assert posted[1] == BRIEF_MARKER
    assert posted[2] == "## Implementation brief"


def test_needs_info_may_omit_steps_and_tests() -> None:
    brief = parse_brief(NEEDS_INFO_BRIEF, has_parent=False)
    assert brief.status == "plan:needs-info"
    assert brief.questions_present


def test_needs_info_requires_questions() -> None:
    text = NEEDS_INFO_BRIEF.split("### Questions")[0]
    with pytest.raises(ContractViolation, match="V-BRIEF-5"):
        parse_brief(text, has_parent=False)


@pytest.mark.parametrize(
    ("text", "rule"),
    [
        ("STATUS: plan:ready|plan:needs-info\n" + READY_BRIEF.split("\n", 1)[1], "V-BRIEF-1"),
        ("```\n" + READY_BRIEF + "```\n", "V-BRIEF-1"),
        (READY_BRIEF.replace("<!-- issue-enhancer -->", "<!-- other -->"), "V-BRIEF-2"),
        (READY_BRIEF + "x" * 70_000, "V-BRIEF-3"),
        (READY_BRIEF + "\n### Risks\nNone.\n", "V-BRIEF-6"),
    ],
)
def test_brief_violations(text: str, rule: str) -> None:
    with pytest.raises(ContractViolation, match=rule):
        parse_brief(text, has_parent=False)


def test_ready_brief_missing_tests_is_rejected() -> None:
    with pytest.raises(ContractViolation, match="Tests"):
        parse_brief(READY_BRIEF.split("### Tests")[0], has_parent=False)


def test_split_on_a_slice_is_a_violation() -> None:
    assert parse_brief(SPLIT_TEXT, has_parent=False).is_split
    with pytest.raises(ContractViolation, match="V-BRIEF-7"):
        parse_brief(SPLIT_TEXT, has_parent=True)


# Split -------------------------------------------------------------------------


def test_split_parses_summary_and_slices() -> None:
    plan = parse_split(SPLIT_TEXT, SplitConfig())
    assert plan.summary == "Two parts: the parser, then the CLI."
    assert [s.title for s in plan.slices] == ["Parser", "CLI"]
    assert plan.slices[0].body.startswith("Deliver the parser.")
    assert "Out of scope: CLI." in plan.slices[0].body


def test_split_renders_slice_issue() -> None:
    plan = parse_split(SPLIT_TEXT, SplitConfig())
    issue = plan.render_slice(2, parent_number=7, parent_title="Big thing")
    assert issue.title == "[2/2] CLI"
    lines = issue.body.split("\n")
    assert lines[0] == "Part 2 of 2 of #7 (Big thing)."
    assert lines[1] == "Deliver the CLI."
    assert lines[-1] == slice_marker(7, 2, 2)
    assert lines[-2] == ""


def test_split_render_applies_neutralizer() -> None:
    plan = parse_split(SPLIT_TEXT, SplitConfig())
    issue = plan.render_slice(1, parent_number=7, parent_title="T", neutralize=str.upper)
    assert "DELIVER THE PARSER." in issue.body


@pytest.mark.parametrize(
    ("text", "message"),
    [
        (SPLIT_TEXT.replace("### 2. CLI", "### 3. CLI"), "slice 2 is numbered 3"),
        (SPLIT_TEXT.split("### 2.")[0], "A split needs 2 or 3 slices, got 1"),
        (SPLIT_TEXT.replace("Deliver the CLI.\n- AC-1: runs\n", "  \n"), "Slice 2 is empty"),
    ],
)
def test_split_violations(text: str, message: str) -> None:
    with pytest.raises(ContractViolation, match=message):
        parse_split(text, SplitConfig())


def test_split_too_many_slices() -> None:
    extra = "".join(f"\n### {n}. Part {n}\nBody {n}.\n" for n in (3, 4))
    with pytest.raises(ContractViolation, match="got 4"):
        parse_split(SPLIT_TEXT + extra, SplitConfig())


def test_r14_title_cut_never_splits_en_dash() -> None:
    title = "a" * 99 + "\u2013" + "b" * 10
    cut = truncate_title(title, 100)
    assert len(cut) == 100
    assert cut.endswith("\u2013")
    assert cut.encode("utf-8").decode("utf-8") == cut


def test_title_cut_keeps_combining_mark_with_base() -> None:
    title = "a" * 99 + "e\u0301" + "zz"  # e + combining acute straddles the cut
    cut = truncate_title(title, 100)
    assert cut == "a" * 99


def test_split_titles_truncated_to_config() -> None:
    text = SPLIT_TEXT.replace("### 1. Parser", "### 1. " + "\u2013" * 120)
    plan = parse_split(text, SplitConfig(title_max_chars=100))
    assert plan.slices[0].title == "\u2013" * 100


# Reviewer verdict ------------------------------------------------------------------


def test_approve_without_findings() -> None:
    verdict = parse_verdict("VERDICT: approve\n")
    assert verdict.decision == "approve"
    assert verdict.must == [] and verdict.violation is None


def test_changes_with_must_repeat_and_follow_up() -> None:
    text = (
        "VERDICT: changes\n"
        "- [MUST] src/a.py:3 crashes on None\n"
        "  Fix: guard in parse()\n"
        "- [MUST] REPEAT src/b.py:9 still wrong\n"
        "  Fix: use x\n"
        "- [FOLLOW-UP] src/c.py:1 slow loop\n"
    )
    verdict = parse_verdict(text)
    assert verdict.decision == "changes"
    assert len(verdict.must) == 2
    assert verdict.must[0].endswith("Fix: guard in parse()")
    assert verdict.repeats == 1
    assert verdict.follow_ups == ["- [FOLLOW-UP] src/c.py:1 slow loop"]


def test_r13_approve_with_must_becomes_changes() -> None:
    verdict = parse_verdict("VERDICT: approve\n- [MUST] a.py:1 bug\n  Fix: x\n")
    assert verdict.decision == "changes"
    assert verdict.violation is not None


@pytest.mark.parametrize(
    "text",
    ["\nVERDICT: approve", " VERDICT: approve", "VERDICT: approve ", "Verdict: approve", ""],
)
def test_malformed_first_line(text: str) -> None:
    with pytest.raises(ContractViolation, match=MALFORMED):
        parse_verdict(text)


def test_too_many_findings() -> None:
    text = "VERDICT: changes\n" + "".join(f"- [MUST] a.py:{n} x\n" for n in range(13))
    with pytest.raises(ContractViolation):
        parse_verdict(text)


# Acceptance ------------------------------------------------------------------------

IDS = ["P-AC-1", "S1-AC-1", "S2-AC-1"]

ACCEPT_TEXT = """\
VERDICT: accept
- [PASS] P-AC-1: tests/test_x.py::test_end_to_end
- [PASS] S1-AC-1: src/a.py:10
- [PASS] S2-AC-1: tests/test_cli.py::test_runs
"""


def test_accept_parses() -> None:
    verdict = parse_acceptance(ACCEPT_TEXT, IDS, checks_passed=True)
    assert verdict.accepted and not verdict.forced_by_checks
    assert [r.criterion for r in verdict.results] == IDS


def test_failed_checks_force_reject() -> None:
    verdict = parse_acceptance(ACCEPT_TEXT, IDS, checks_passed=False)
    assert verdict.decision == "reject"
    assert verdict.forced_by_checks


def test_reject_with_fail_and_fix() -> None:
    text = ACCEPT_TEXT.replace("VERDICT: accept", "VERDICT: reject").replace(
        "- [PASS] S2-AC-1: tests/test_cli.py::test_runs",
        "- [FAIL] S2-AC-1: CLI exits 1\n  Fix: return 0 from main",
    )
    verdict = parse_acceptance(text, IDS, checks_passed=True)
    assert verdict.decision == "reject"
    (failure,) = verdict.failures
    assert failure.criterion == "S2-AC-1"
    assert failure.detail == "CLI exits 1\nFix: return 0 from main"


@pytest.mark.parametrize(
    ("text", "rule"),
    [
        ("VERDICT: maybe\n", "V-ACC-1"),
        (ACCEPT_TEXT.replace("- [PASS] P-AC-1: tests/test_x.py::test_end_to_end\n", ""), "missing"),
        (ACCEPT_TEXT + "- [PASS] P-AC-1: again\n", "repeated"),
        (ACCEPT_TEXT + "- [PASS] S9-AC-1: what\n", "unknown"),
        (ACCEPT_TEXT.replace("[PASS] S1-AC-1", "[FAIL] S1-AC-1"), "V-ACC-3"),
    ],
)
def test_acceptance_violations(text: str, rule: str) -> None:
    with pytest.raises(ContractViolation, match=rule):
        parse_acceptance(text, IDS, checks_passed=True)


# --- V-REV-5: an approval proves every criterion -----------------------------------------


def test_an_approval_lists_evidence_for_every_required_criterion() -> None:
    verdict = parse_verdict(
        "VERDICT: approve\n- [PASS] AC-1: tests/test_a.py: test_one\n- [PASS] AC-2: app.js:40\n",
        ["AC-1", "AC-2"],
    )
    assert verdict.passed == {"AC-1": "tests/test_a.py: test_one", "AC-2": "app.js:40"}


def test_an_approval_missing_a_criterion_is_malformed() -> None:
    with pytest.raises(ContractViolation, match="missing AC-2"):
        parse_verdict("VERDICT: approve\n- [PASS] AC-1: test_one\n", ["AC-1", "AC-2"])


def test_changes_need_no_pass_lines_and_pass_lines_are_not_findings() -> None:
    must = "\n".join(f"- [MUST] a.py:{n} bug\n  Fix: x" for n in range(12))
    passes = "\n".join(f"- [PASS] AC-{n}: t{n}" for n in range(1, 6))
    verdict = parse_verdict(f"VERDICT: changes\n{must}\n{passes}\n", ["AC-1", "AC-9"])
    assert verdict.blocking and len(verdict.must) == 12 and len(verdict.passed) == 5
