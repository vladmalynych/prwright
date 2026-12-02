"""`FakeEngine` tests: scripted steps, edits, callables and request recording."""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path

import pytest

from prwright.engines.base import AgentEngine, AgentRequest, AgentResult
from prwright.engines.fake import FakeEngine, FakeStep


def request(workdir: Path, prompt: str = "do it", session: str | None = None) -> AgentRequest:
    return AgentRequest(
        agent_id="developer",
        prompt=prompt,
        workdir=workdir,
        timeout=timedelta(minutes=1),
        title="aib implement #1 r1",
        session=session,
    )


def test_fake_applies_edits_and_returns_result(tmp_path: Path) -> None:
    engine = FakeEngine([FakeStep("done", edits={"src/app.py": "print(1)\n", "README": "x"})])
    result = engine.run(request(tmp_path))
    assert result.ok
    assert result.final_text == "done"
    assert (tmp_path / "src" / "app.py").read_text(encoding="utf-8") == "print(1)\n"
    assert (tmp_path / "README").read_text(encoding="utf-8") == "x"
    assert engine.remaining == 0


def test_fake_replays_in_order_and_records_requests(tmp_path: Path) -> None:
    engine = FakeEngine([FakeStep("first"), FakeStep("", status="incomplete")])
    first = engine.run(request(tmp_path, "a"))
    second = engine.run(request(tmp_path, "b", session=first.session_id))
    assert (first.status, second.status) == ("ok", "incomplete")
    assert [r.prompt for r in engine.requests] == ["a", "b"]
    assert second.session_id == first.session_id


def test_fake_accepts_callables(tmp_path: Path) -> None:
    def failing(req: AgentRequest) -> AgentResult:
        return AgentResult(status="failed", final_text="", exit_code=1, error=req.prompt)

    engine = FakeEngine([failing])
    result = engine.run(request(tmp_path, "boom"))
    assert result.status == "failed"
    assert result.error == "boom"


def test_fake_raises_when_script_exhausted(tmp_path: Path) -> None:
    engine = FakeEngine([])
    with pytest.raises(AssertionError, match="exhausted"):
        engine.run(request(tmp_path))
    assert len(engine.requests) == 1


def test_fake_satisfies_protocol() -> None:
    engine: AgentEngine = FakeEngine([])
    assert engine.name == "fake"
