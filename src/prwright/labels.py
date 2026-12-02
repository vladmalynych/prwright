"""Labels as a projection of state (README 4.5, 5.14).

One function decides the bot-owned labels. The caller applies the difference
label by label, so labels outside the bot's namespace are never touched.
"""

from __future__ import annotations

from dataclasses import dataclass

from prwright.markers import PROJECTION_LABELS, Label
from prwright.state import BotState, Phase, Role


@dataclass(frozen=True)
class LabelChange:
    add: frozenset[str]
    remove: frozenset[str]

    @property
    def empty(self) -> bool:
        return not self.add and not self.remove


def desired_issue_labels(state: BotState) -> frozenset[str]:
    """The bot-owned labels an issue should carry, given its state."""
    wanted: set[str] = set()
    if state.brief is not None:
        wanted.add(state.brief.status)
    if state.role in (Role.PARENT, Role.SINGLE) and state.approved is not None:
        wanted.add(Label.APPROVED)
    if state.phase == Phase.VALIDATING:
        wanted.add(Label.VALIDATING)
    if state.halted is not None and state.role in (Role.PARENT, Role.SINGLE):
        wanted.add(Label.AI_NEEDS_HUMAN)
    if state.run is not None and state.run.result is None:
        wanted.add(Label.RUNNING)
    if state.pr is not None and state.phase == Phase.PR_OPEN:
        wanted.add(Label.HAS_PR)
    if state.run is not None and state.run.result in ("needs-human", "error") and state.pr is None:
        wanted.add(Label.AGENT_NEEDS_HUMAN)
    return frozenset(wanted)


def desired_pr_labels(result: str, deps_changed: bool) -> frozenset[str]:
    """Labels for an agent PR: exactly one of ready-for-human / needs-human."""
    wanted = {Label.READY_FOR_HUMAN if result == "approved" else Label.AGENT_NEEDS_HUMAN}
    if deps_changed:
        wanted.add(Label.DEPS_CHANGE)
    return frozenset(str(label) for label in wanted)


def diff_labels(current: tuple[str, ...], desired: frozenset[str]) -> LabelChange:
    """Compute the changes needed, restricted to bot-owned labels (R-LABEL-1)."""
    owned_now = {label for label in current if label in PROJECTION_LABELS}
    return LabelChange(
        add=frozenset(desired - owned_now),
        remove=frozenset(owned_now - desired),
    )
