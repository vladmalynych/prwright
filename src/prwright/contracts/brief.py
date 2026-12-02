"""Enhancer output contract: the implementation brief (README 5.3, V-BRIEF-1..7).

`parse_brief` validates the raw agent text and returns a `Brief`. The secret scan
(V-BRIEF-4) is not done here: the caller runs `prwright.secrets.SecretScanner` on the
text, because the parser has no access to secret values.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal, cast

from prwright.errors import ContractViolation
from prwright.markers import BRIEF_MARKER, LEGACY_BRIEF_MARKER

BriefStatus = Literal["plan:ready", "plan:needs-info", "plan:blocked", "plan:split"]

MAX_BRIEF_BYTES = 65_536
BRIEF_HEADING = "## Implementation brief"
SPLIT_HEADING = "## Split plan"

REQUIRED_SECTIONS = ("Goal", "Acceptance criteria", "Where to change", "Steps", "Tests")
#: Sections V-BRIEF-5 lets a `plan:needs-info` brief omit.
NEEDS_INFO_OPTIONAL = frozenset({"Steps", "Tests"})
OPTIONAL_SECTIONS = (
    "Decisions",
    "Out of scope",
    "Interface changes",
    "Risks",
    "Diagram",
    "Questions",
)

_STATUS_LINE = re.compile(r"^STATUS: (plan:(?:ready|needs-info|blocked|split))$")
_SECTION = re.compile(r"^### (.+?)\s*$")
_AC_ITEM = re.compile(r"^- \[[ xX]\] (AC-[0-9]+): (.+)$")
_EMPTY_BODIES = frozenset({"", "none", "none.", "n/a"})


@dataclass(frozen=True)
class Brief:
    """A validated enhancer output.

    `body` is the agent text as received (line 2 is the agent's own marker);
    `posted_body()` gives the form the Applier posts (README 5.3, "Posted form").
    """

    status: BriefStatus
    body: str
    questions_present: bool
    sections: tuple[str, ...] = ()
    acceptance_criteria: tuple[str, ...] = ()  # "AC-1: text", in order

    @property
    def is_split(self) -> bool:
        return self.status == "plan:split"

    def posted_body(self) -> str:
        """Return the body with line 2 swapped for `BRIEF_MARKER`."""
        lines = self.body.split("\n")
        lines[1] = BRIEF_MARKER
        return "\n".join(lines)


def parse_brief(text: str, *, has_parent: bool) -> Brief:
    """Validate enhancer output against V-BRIEF-1..3 and 5..7.

    Raises `ContractViolation` with a one-line reason on the first broken rule.
    """
    if len(text.encode("utf-8")) > MAX_BRIEF_BYTES:
        raise ContractViolation(f"Brief is larger than {MAX_BRIEF_BYTES} bytes (V-BRIEF-3)")

    body = text.replace("\r\n", "\n").rstrip("\n")
    lines = body.split("\n")
    status = _parse_status(lines[0])
    if len(lines) < 2 or lines[1] != LEGACY_BRIEF_MARKER:
        raise ContractViolation(f"Line 2 must be exactly {LEGACY_BRIEF_MARKER} (V-BRIEF-2)")
    if sum(1 for line in lines if line.lstrip().startswith("```")) % 2:
        raise ContractViolation("Brief has an unbalanced code fence (V-BRIEF-6)")

    if status == "plan:split":
        if has_parent:
            raise ContractViolation(
                "plan:split on an issue that has a parent: it is already a slice (V-BRIEF-7)"
            )
        _expect_heading(lines, SPLIT_HEADING)
        return Brief(status=status, body=body, questions_present=False)

    _expect_heading(lines, BRIEF_HEADING)
    sections = _split_sections(lines[2:])
    _check_sections(status, sections)
    return Brief(
        status=status,
        body=body,
        questions_present="Questions" in sections,
        sections=tuple(sections),
        acceptance_criteria=_acceptance_criteria(sections.get("Acceptance criteria", "")),
    )


def _parse_status(line: str) -> BriefStatus:
    match = _STATUS_LINE.match(line)
    if match is None:
        raise ContractViolation(
            "Line 1 must be 'STATUS: plan:ready|needs-info|blocked|split' (V-BRIEF-1)"
        )
    return cast(BriefStatus, match.group(1))


def _expect_heading(lines: list[str], heading: str) -> None:
    first = next((line for line in lines[2:] if line.strip()), "")
    if first.strip() != heading:
        raise ContractViolation(f"Expected '{heading}' after the marker line")


def _section_name(title: str) -> str:
    """Map a heading such as 'Diagram (Mermaid)' to its canonical name."""
    for name in (*REQUIRED_SECTIONS, *OPTIONAL_SECTIONS):
        if title == name or title.startswith(name + " "):
            return name
    return title


def _split_sections(lines: list[str]) -> dict[str, str]:
    """Group the lines under each `### ` heading. Text before the first is the preamble."""
    sections: dict[str, list[str]] = {}
    current: list[str] | None = None
    for line in lines:
        match = _SECTION.match(line)
        if match:
            name = _section_name(match.group(1))
            if name in sections:
                raise ContractViolation(f"Section '{name}' appears twice")
            current = sections[name] = []
        elif current is not None:
            current.append(line)
    return {name: "\n".join(body).strip() for name, body in sections.items()}


def _check_sections(status: BriefStatus, sections: dict[str, str]) -> None:
    for name in REQUIRED_SECTIONS:
        if name not in sections:
            if status == "plan:needs-info" and name in NEEDS_INFO_OPTIONAL:
                continue
            raise ContractViolation(f"Missing section '### {name}'")
    if status == "plan:needs-info" and "Questions" not in sections:
        raise ContractViolation("plan:needs-info requires '### Questions' (V-BRIEF-5)")
    for name, content in sections.items():
        if content.lower() in _EMPTY_BODIES:
            raise ContractViolation(f"Section '{name}' is empty; omit it instead (V-BRIEF-6)")


def _acceptance_criteria(section: str) -> tuple[str, ...]:
    items = []
    for line in section.split("\n"):
        match = _AC_ITEM.match(line.strip())
        if match:
            items.append(f"{match.group(1)}: {match.group(2).strip()}")
    return tuple(items)
