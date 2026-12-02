"""State codec (R23) and label projection (R9, R-LABEL-1)."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from prwright.errors import StateCorrupt
from prwright.labels import desired_issue_labels, desired_pr_labels, diff_labels
from prwright.markers import STATUS_MARKER
from prwright.state import BotState, HaltReason, Phase, Role, RunInfo, StateCodec


def test_codec_round_trip_escapes_dangerous_text() -> None:
    state = BotState(issue=52, role=Role.SINGLE)
    state.halt(HaltReason.NEEDS_INFO, "a --> b <tag> & c", by="test")
    block = StateCodec.encode(state)
    payload = block.removeprefix("<!-- prwright:state").removesuffix("-->")
    assert "-->" not in payload and "<" not in payload and "&" not in payload
    decoded = StateCodec.decode(f"{STATUS_MARKER}\ntext\n{block}")
    assert decoded == state


@pytest.mark.parametrize(
    "body",
    ["no block here", "<!-- prwright:state\n{not json\n-->", "<!-- prwright:state\n{}"],
)
def test_corrupt_state_never_guesses(body: str) -> None:
    with pytest.raises(StateCorrupt):
        StateCodec.decode(body)


def test_decode_uses_last_block() -> None:
    first = StateCodec.encode(BotState(issue=1, role=Role.SINGLE))
    last = StateCodec.encode(BotState(issue=2, role=Role.PARENT))
    assert StateCodec.decode(first + "\n" + last).issue == 2


def test_history_is_capped() -> None:
    state = BotState(issue=1, role=Role.SINGLE)
    for i in range(30):
        state.move_to(Phase.PLANNING if i % 2 else Phase.PLANNED, by="t")
    assert len(state.history) == 20


def test_running_label_removed_when_run_finishes() -> None:  # R9
    state = BotState(issue=1, role=Role.SINGLE)
    state.run = RunInfo(kind="implement", run_id=7, started_at=datetime.now(UTC))
    assert "agent:running" in desired_issue_labels(state)
    state.run.result = "approved"
    assert "agent:running" not in desired_issue_labels(state)


def test_diff_only_touches_bot_labels() -> None:
    change = diff_labels(("bug", "plan:ready", "ai:stop"), frozenset({"plan:split"}))
    assert change.add == {"plan:split"}
    assert change.remove == {"plan:ready"}


def test_pr_labels_are_exclusive() -> None:
    assert desired_pr_labels("approved", False) == {"agent:ready-for-human"}
    assert desired_pr_labels("needs-human", True) == {"agent:needs-human", "agent:deps-change"}
