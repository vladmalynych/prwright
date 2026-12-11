"""Acceptance criteria across the issue, the brief, the review and the merge (README 5.3, 5.7).

* The issue lists its criteria as bullets under an `Acceptance criteria` heading.
* Each brief criterion `- [ ] AC-n: <text> (issue 1, 3)` names the issue criteria it
  covers; `coverage_problem` rejects a brief that leaves one uncovered (V-BRIEF-8).
* After the merge, `tick_brief` and `tick_issue_items` flip `- [ ]` to `- [x]` for the
  criteria the reviewer proved, and `only_ticks_changed` lets the Applier verify that
  nothing else in the owner's text moved.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence

_AC_HEADING = re.compile(r"^#{2,3} Acceptance criteria\s*$")
_HEADING = re.compile(r"^#{1,3} ")
_BULLET = re.compile(r"^[-*] (?:\[[ xX]\] )?(.+)$")
_BRIEF_AC = re.compile(r"^- \[[ xX]\] (AC-[0-9]+): (.+)$")
_COVERAGE = re.compile(r"\s*\(issue ((?:[0-9]+\s*,\s*)*[0-9]+)\)\s*$")
_UNCHECKED = re.compile(r"^(\s*[-*] )\[ \]( )")


def issue_criteria(body: str) -> list[str]:
    """The bullets under the body's `## Acceptance criteria` heading, in order (README 5.1)."""
    return [text for _, text in _issue_bullets(body.splitlines())]


def brief_criteria(brief: str) -> list[tuple[str, str]]:
    """(`AC-n`, text) of every brief criterion, coverage suffix included, in order."""
    items = []
    for line in brief.splitlines():
        match = _BRIEF_AC.match(line.strip())
        if match:
            items.append((match.group(1), match.group(2).strip()))
    return items


def covered_items(text: str) -> tuple[int, ...]:
    """The issue criteria a brief criterion's `(issue 1, 3)` suffix names."""
    match = _COVERAGE.search(text)
    if match is None:
        return ()
    return tuple(int(n) for n in match.group(1).split(","))


def without_coverage(text: str) -> str:
    return _COVERAGE.sub("", text).rstrip()


def coverage_problem(criteria: Sequence[tuple[str, str]], issue_count: int) -> str | None:
    """Why the brief criteria do not cover every issue criterion, or None (V-BRIEF-8)."""
    if issue_count == 0:
        return None
    covered: set[int] = set()
    for ac_id, text in criteria:
        for n in covered_items(text):
            if not 1 <= n <= issue_count:
                return f"{ac_id} names issue criterion {n}, but the issue lists {issue_count}"
            covered.add(n)
    missing = [n for n in range(1, issue_count + 1) if n not in covered]
    if not missing:
        return None
    return (
        f"The issue lists {issue_count} acceptance criteria and no AC covers "
        f"{', '.join(map(str, missing))}. End every AC with '(issue n, m)' naming the "
        "issue criteria it covers, and cover each of them (V-BRIEF-8)"
    )


def tick_brief(brief: str, ac_ids: Iterable[str]) -> str:
    """Tick `- [ ] AC-n:` for each id in `ac_ids`; every other line stays as it was."""
    wanted = set(ac_ids)
    lines = brief.splitlines(keepends=True)
    for i, line in enumerate(lines):
        match = _BRIEF_AC.match(line.strip())
        if match and match.group(1) in wanted:
            lines[i] = _tick(line)
    return "".join(lines)


def tick_issue_items(body: str, items: Iterable[int]) -> str:
    """Tick the n-th criterion (1-based) of the issue for each n in `items`.

    Only checkbox bullets change; a plain bullet has nothing to tick.
    """
    wanted = set(items)
    lines = body.splitlines(keepends=True)
    for n, (index, _) in enumerate(_issue_bullets(lines), start=1):
        if n in wanted:
            lines[index] = _tick(lines[index])
    return "".join(lines)


def only_ticks_changed(before: str, after: str) -> bool:
    """True when `after` differs from `before` only by `[ ]` -> `[x]` on bullet lines."""
    old, new = before.splitlines(keepends=True), after.splitlines(keepends=True)
    if len(old) != len(new):
        return False
    return all(a == b or _tick(a) == b for a, b in zip(old, new, strict=True))


def _issue_bullets(lines: Sequence[str]) -> list[tuple[int, str]]:
    """(line index, text) of each bullet in the acceptance-criteria section."""
    bullets: list[tuple[int, str]] = []
    inside = False
    for index, line in enumerate(lines):
        stripped = line.strip()
        if _AC_HEADING.match(stripped):
            inside = True
        elif inside and _HEADING.match(stripped):
            break
        elif inside and (match := _BULLET.match(stripped)):
            bullets.append((index, match.group(1).strip()))
    return bullets


def _tick(line: str) -> str:
    return _UNCHECKED.sub(r"\1[x]\2", line, count=1)
