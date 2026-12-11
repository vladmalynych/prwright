"""Reviewer verdict contract (README 5.7, V-REV-1..4)."""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Literal

from prwright.errors import ContractViolation

Decision = Literal["approve", "changes"]

MAX_FINDINGS = 12
MALFORMED = "Malformed reviewer verdict."

_FIRST_LINE = re.compile(r"^VERDICT: (approve|changes)$")
_MUST = "- [MUST] "
_REPEAT = "- [MUST] REPEAT "
_FOLLOW_UP = "- [FOLLOW-UP] "
_FINDING = "- ["
_PASS = re.compile(r"^- \[PASS\] (AC-[0-9]+): (.+)$")


@dataclass(frozen=True)
class ReviewVerdict:
    """A parsed reviewer verdict.

    `must` holds each blocking finding with its indented `Fix:` lines. `violation`
    is set when the reviewer approved with a MUST and the decision was turned into
    `changes` (V-REV-4).
    """

    decision: Decision
    must: list[str] = field(default_factory=list)
    repeats: int = 0
    follow_ups: list[str] = field(default_factory=list)
    violation: str | None = None
    #: `AC-n` -> evidence, from the `- [PASS] AC-n: <evidence>` lines (V-REV-5).
    passed: dict[str, str] = field(default_factory=dict)

    @property
    def blocking(self) -> bool:
        return self.decision == "changes"


def parse_verdict(text: str, required: Sequence[str] = ()) -> ReviewVerdict:
    """Parse reviewer output. Raises `ContractViolation(MALFORMED)` on V-REV-1/3.

    An approval must prove every criterion in `required` with a `[PASS]` line (V-REV-5).
    """
    lines = text.replace("\r\n", "\n").rstrip("\n").split("\n")
    match = _FIRST_LINE.match(lines[0])
    if match is None:
        raise ContractViolation(MALFORMED)
    decision: Decision = "approve" if match.group(1) == "approve" else "changes"

    passed: dict[str, str] = {}
    for line in lines[1:]:
        if match := _PASS.match(line):
            passed[match.group(1)] = match.group(2).strip()
    findings = [item for item in _group_findings(lines[1:]) if not _PASS.match(item)]
    if len(findings) > MAX_FINDINGS:
        raise ContractViolation(f"{MALFORMED} {len(findings)} findings, at most {MAX_FINDINGS}")

    must = [item for item in findings if item.startswith(_MUST)]
    follow_ups = [item for item in findings if item.startswith(_FOLLOW_UP)]
    repeats = sum(1 for item in must if item.startswith(_REPEAT))

    violation = None
    if decision == "approve" and must:
        decision = "changes"
        violation = f"VERDICT: approve with {len(must)} [MUST] finding(s); treated as changes"
    missing = [ac for ac in required if ac not in passed]
    if decision == "approve" and missing:
        raise ContractViolation(
            f"{MALFORMED} An approval needs '- [PASS] AC-n: <test name or file:line>' "
            f"for every acceptance criterion; missing {', '.join(missing)}"
        )
    return ReviewVerdict(
        decision=decision,
        must=must,
        repeats=repeats,
        follow_ups=follow_ups,
        violation=violation,
        passed=passed,
    )


def _group_findings(lines: list[str]) -> list[str]:
    """Join each `- [` finding with the indented lines that follow it."""
    findings: list[list[str]] = []
    for line in lines:
        if line.startswith(_FINDING):
            findings.append([line])
        elif findings and (line.startswith((" ", "\t")) or not line.strip()):
            findings[-1].append(line)
    return ["\n".join(item).rstrip() for item in findings]
