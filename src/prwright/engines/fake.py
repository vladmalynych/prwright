"""`FakeEngine`: a scripted `AgentEngine` for tests (README 3.5).

Each `run()` consumes the next script entry. A `FakeStep` writes its file edits into
the request's workdir and returns a canned result; a callable gets the request and
returns any `AgentResult` it likes, for cases a `FakeStep` cannot express.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from typing import TypeAlias

from prwright.engines.base import AgentRequest, AgentResult, AgentStatus


@dataclass(frozen=True)
class FakeStep:
    """One scripted agent call: edits to apply (relative path -> content) and a result."""

    final_text: str
    status: AgentStatus = "ok"
    edits: Mapping[str, str] = field(default_factory=dict)


ScriptEntry: TypeAlias = FakeStep | Callable[[AgentRequest], AgentResult]


class FakeEngine:
    """Replays a script of `FakeStep`s or callables and records every request."""

    name = "fake"

    def __init__(self, script: Iterable[ScriptEntry]) -> None:
        self._script: deque[ScriptEntry] = deque(script)
        self.requests: list[AgentRequest] = []

    @property
    def remaining(self) -> int:
        """Number of script entries not yet consumed."""
        return len(self._script)

    def run(self, request: AgentRequest) -> AgentResult:
        self.requests.append(request)
        if not self._script:
            raise AssertionError(f"FakeEngine script exhausted at call {len(self.requests)}")
        entry = self._script.popleft()
        if isinstance(entry, FakeStep):
            return self._play(entry, request)
        return entry(request)

    def _play(self, step: FakeStep, request: AgentRequest) -> AgentResult:
        for rel, content in step.edits.items():
            target = request.workdir / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
        return AgentResult(
            status=step.status,
            final_text=step.final_text,
            session_id=request.session or f"fake-session-{len(self.requests)}",
            exit_code=0 if step.status in ("ok", "incomplete") else 1,
            steps=1,
            tool_calls=len(step.edits),
            engine_version="fake",
        )
