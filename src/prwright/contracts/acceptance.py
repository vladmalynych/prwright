"""Acceptance agent contract (README 5.8, V-ACC-1..3).

V-ACC-4 (one repair re-prompt, then `contract_violation`) is the caller's job: this
module only raises `ContractViolation`.
"""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass
from typing import Literal

from prwright.errors import ContractViolation

AcceptanceDecision = Literal["accept", "reject"]
Outcome = Literal["PASS", "FAIL"]

_FIRST_LINE = re.compile(r"^VERDICT: (accept|reject)$")
_ITEM = re.compile(r"^- \[(PASS|FAIL)\] (P-AC-[0-9]+|S[0-9]+-AC-[0-9]+): (.*)$")


@dataclass(frozen=True)
class CriterionResult:
    """One `[PASS]` or `[FAIL]` line, with any indented `Fix:` lines in `detail`."""

    criterion: str
    outcome: Outcome
    detail: str


@dataclass(frozen=True)
class AcceptanceVerdict:
    """A parsed acceptance verdict.

    `forced_by_checks` is true when the agent said `accept` but the checks failed,
    so the decision was forced to `reject` (V-ACC-3).
    """

    decision: AcceptanceDecision
    results: tuple[CriterionResult, ...]
    forced_by_checks: bool = False

    @property
    def accepted(self) -> bool:
        return self.decision == "accept"

    @property
    def failures(self) -> tuple[CriterionResult, ...]:
        return tuple(r for r in self.results if r.outcome == "FAIL")


def parse_acceptance(text: str, expected_ids: list[str], checks_passed: bool) -> AcceptanceVerdict:
    """Parse and validate the acceptance agent output against `expected_ids`."""
    lines = text.replace("\r\n", "\n").rstrip("\n").split("\n")
    match = _FIRST_LINE.match(lines[0])
    if match is None:
        raise ContractViolation("Line 1 must be 'VERDICT: accept' or 'VERDICT: reject' (V-ACC-1)")
    said: AcceptanceDecision = "accept" if match.group(1) == "accept" else "reject"

    results = _parse_results(lines[1:])
    _check_coverage(results, expected_ids)

    has_fail = any(r.outcome == "FAIL" for r in results)
    if said == "accept" and has_fail:
        raise ContractViolation("VERDICT: accept with [FAIL] lines (V-ACC-3)")

    forced = said == "accept" and not checks_passed
    decision: AcceptanceDecision = "reject" if forced else said
    return AcceptanceVerdict(decision=decision, results=results, forced_by_checks=forced)


def _parse_results(lines: list[str]) -> tuple[CriterionResult, ...]:
    entries: list[tuple[str, Outcome, list[str]]] = []
    for line in lines:
        match = _ITEM.match(line)
        if match:
            outcome: Outcome = "PASS" if match.group(1) == "PASS" else "FAIL"
            entries.append((match.group(2), outcome, [match.group(3)]))
        elif entries and line.startswith((" ", "\t")):
            entries[-1][2].append(line.strip())
        elif line.strip():
            raise ContractViolation(f"Unexpected line in acceptance verdict: {line[:80]!r}")
    return tuple(
        CriterionResult(criterion=cid, outcome=outcome, detail="\n".join(detail).strip())
        for cid, outcome, detail in entries
    )


def _check_coverage(results: tuple[CriterionResult, ...], expected_ids: list[str]) -> None:
    """V-ACC-2: every listed criterion appears exactly once, and no others."""
    seen = Counter(r.criterion for r in results)
    missing = [cid for cid in expected_ids if seen[cid] == 0]
    repeated = sorted(cid for cid, count in seen.items() if count > 1)
    unknown = sorted(set(seen) - set(expected_ids))
    problems = []
    if missing:
        problems.append("missing " + ", ".join(missing))
    if repeated:
        problems.append("repeated " + ", ".join(repeated))
    if unknown:
        problems.append("unknown " + ", ".join(unknown))
    if problems:
        raise ContractViolation("Criteria " + "; ".join(problems) + " (V-ACC-2)")
