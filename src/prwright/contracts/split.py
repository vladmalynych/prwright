"""Split block contract and sub-issue rendering (README 5.4 V-SPLIT-1..5, and 5.5)."""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass

from prwright.config import SplitConfig
from prwright.errors import ContractViolation
from prwright.markers import BRIEF_MARKER, LEGACY_BRIEF_MARKER, slice_marker

_SLICE_HEADING = re.compile(r"^### ([0-9]+)\. (.+)$")
_STATUS_PREFIX = "STATUS: "
_SPLIT_HEADING = "## Split plan"

#: Code points that join with the character before them, so a cut must not
#: fall just before them (V-SPLIT-4: cut at a grapheme boundary).
_ZWJ = "\u200d"


@dataclass(frozen=True)
class SlicePlan:
    """One numbered slice of a split plan. `number` is 1-based."""

    number: int
    title: str
    body: str


@dataclass(frozen=True)
class SliceIssue:
    """The title and body of a slice sub-issue, ready to POST (README 5.5)."""

    title: str
    body: str


@dataclass(frozen=True)
class SplitPlan:
    """A validated split plan. The summary goes in the brief comment (V-SPLIT-5)."""

    summary: str
    slices: tuple[SlicePlan, ...]

    @property
    def count(self) -> int:
        return len(self.slices)

    def render_slice(
        self,
        k: int,
        *,
        parent_number: int,
        parent_title: str,
        neutralize: Callable[[str], str] | None = None,
    ) -> SliceIssue:
        """Render slice `k` (1-based) as a sub-issue title and body (README 5.5).

        `neutralize` is the output neutralizer (README 8.6); slice bodies are model text.
        """
        if not 1 <= k <= self.count:
            raise ValueError(f"slice {k} is out of range 1..{self.count}")
        plan = self.slices[k - 1]
        n = self.count
        body = neutralize(plan.body) if neutralize else plan.body
        return SliceIssue(
            title=f"[{k}/{n}] {plan.title}",
            body=(
                f"Part {k} of {n} of #{parent_number} ({parent_title}).\n"
                f"{body}\n\n"
                f"{slice_marker(parent_number, k, n)}"
            ),
        )


def parse_split(text: str, cfg: SplitConfig) -> SplitPlan:
    """Parse a split plan. Accepts the full agent output or only its body.

    Raises `ContractViolation` with the spec's own wording for V-SPLIT-1..3.
    """
    lines = _strip_header(text.replace("\r\n", "\n").rstrip("\n").split("\n"))

    summary_lines: list[str] = []
    raw: list[tuple[int, str, list[str]]] = []
    for line in lines:
        match = _SLICE_HEADING.match(line)
        if match:
            raw.append((int(match.group(1)), match.group(2), []))
        elif raw:
            raw[-1][2].append(line)
        else:
            summary_lines.append(line)

    if not cfg.min_slices <= len(raw) <= cfg.max_slices:
        raise ContractViolation(
            f"A split needs {cfg.min_slices} or {cfg.max_slices} slices, got {len(raw)}"
            if cfg.max_slices - cfg.min_slices == 1
            else f"A split needs {cfg.min_slices} to {cfg.max_slices} slices, got {len(raw)}"
        )

    slices = []
    for expected, (number, title, body_lines) in enumerate(raw, start=1):
        if number != expected:
            raise ContractViolation(f"slice {expected} is numbered {number}")
        title = title.strip()
        body = "\n".join(body_lines).strip()
        if not title or not body:
            raise ContractViolation(f"Slice {expected} is empty")
        slices.append(
            SlicePlan(number=expected, title=truncate_title(title, cfg.title_max_chars), body=body)
        )
    return SplitPlan(summary="\n".join(summary_lines).strip(), slices=tuple(slices))


def truncate_title(title: str, max_chars: int) -> str:
    """Cut `title` to at most `max_chars` code points without splitting a character.

    Stdlib approximation of a grapheme boundary: the cut moves left while it would
    separate a combining mark, a variation selector or a zero-width joiner from the
    character before it (V-SPLIT-4, R14).
    """
    if len(title) <= max_chars:
        return title
    cut = max_chars
    while cut > 0 and (_joins_previous(title[cut]) or title[cut - 1] == _ZWJ):
        cut -= 1
    return title[:cut].rstrip()


def _joins_previous(char: str) -> bool:
    return (
        unicodedata.combining(char) != 0
        or unicodedata.category(char) in {"Mn", "Me", "Mc"}
        or char == _ZWJ
        or "\ufe00" <= char <= "\ufe0f"
    )


def _strip_header(lines: list[str]) -> list[str]:
    """Drop the STATUS line, the marker line and the `## Split plan` heading."""
    if lines and lines[0].startswith(_STATUS_PREFIX):
        lines = lines[1:]
    if lines and lines[0] in (LEGACY_BRIEF_MARKER, BRIEF_MARKER):
        lines = lines[1:]
    while lines and not lines[0].strip():
        lines = lines[1:]
    if lines and lines[0].strip() == _SPLIT_HEADING:
        lines = lines[1:]
    return lines
