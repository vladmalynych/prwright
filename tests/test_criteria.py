"""Acceptance criteria helpers (README 5.3, V-BRIEF-8, tick on merge)."""

from __future__ import annotations

from prwright.criteria import (
    brief_criteria,
    coverage_problem,
    covered_items,
    issue_criteria,
    only_ticks_changed,
    tick_brief,
    tick_issue_items,
    without_coverage,
)

ISSUE = (
    "## Problem / outcome\r\nSort it.\r\n\r\n"
    "### Acceptance criteria\r\n"
    "- [ ] Today sorts by priority.\r\n"
    "- Upcoming sorts too.\r\n"
    "- [ ] Ties keep their order.\r\n\r\n"
    "## Out of scope\r\n- [ ] Not this one.\r\n"
)
BRIEF = (
    "STATUS: plan:ready\n<!-- prwright:brief v1 -->\n## Implementation brief\n\n"
    "### Acceptance criteria\n"
    "- [ ] AC-1: Today lists high first. (issue 1)\n"
    "- [ ] AC-2: Upcoming and ties behave. (issue 2, 3)\n\n"
    "### Steps\n1. - [ ] AC-1: not a criterion line\n"
)


def test_issue_criteria_reads_only_its_section() -> None:
    assert issue_criteria(ISSUE) == [
        "Today sorts by priority.",
        "Upcoming sorts too.",
        "Ties keep their order.",
    ]


def test_brief_criteria_and_their_coverage() -> None:
    criteria = brief_criteria(BRIEF)
    assert [ac for ac, _ in criteria] == ["AC-1", "AC-2"]
    assert covered_items(criteria[1][1]) == (2, 3)
    assert without_coverage(criteria[1][1]) == "Upcoming and ties behave."
    assert covered_items("No suffix here") == ()


def test_coverage_problem() -> None:
    criteria = brief_criteria(BRIEF)
    assert coverage_problem(criteria, 3) is None
    assert coverage_problem(criteria, 0) is None  # the issue lists no criteria
    missing = coverage_problem(criteria[:1], 3)
    assert missing is not None and "no AC covers 2, 3" in missing
    out_of_range = coverage_problem(criteria, 2)
    assert out_of_range is not None and "names issue criterion 3" in out_of_range
    assert coverage_problem([("AC-1", "no suffix")], 1) is not None


def test_tick_issue_items_changes_only_the_named_checkboxes() -> None:
    ticked = tick_issue_items(ISSUE, [1, 2, 3])

    assert "- [x] Today sorts by priority.\r\n" in ticked
    assert "- Upcoming sorts too.\r\n" in ticked  # a plain bullet has no box
    assert "- [x] Ties keep their order.\r\n" in ticked
    assert "- [ ] Not this one." in ticked  # outside the criteria section
    assert only_ticks_changed(ISSUE, ticked)


def test_tick_brief_ticks_criteria_lines_only() -> None:
    ticked = tick_brief(BRIEF, ["AC-2"])

    assert "- [x] AC-2: Upcoming and ties behave. (issue 2, 3)\n" in ticked
    assert "- [ ] AC-1: Today lists high first." in ticked
    assert "1. - [ ] AC-1: not a criterion line" in ticked
    assert only_ticks_changed(BRIEF, ticked)


def test_only_ticks_changed_refuses_any_other_edit() -> None:
    assert only_ticks_changed(ISSUE, ISSUE)
    assert not only_ticks_changed(ISSUE, ISSUE.replace("Sort it.", "Sort it!"))
    assert not only_ticks_changed(ISSUE, ISSUE + "- [x] extra\r\n")
    assert not only_ticks_changed("- [x] done\n", "- [ ] done\n")  # never untick
