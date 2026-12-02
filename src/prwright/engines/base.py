"""The `AgentEngine` protocol (README 3.5). Swapping OpenCode for another CLI agent
means writing one new class that satisfies this protocol."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path
from typing import Literal, Protocol

AgentStatus = Literal["ok", "incomplete", "failed", "timeout", "infra_error"]


@dataclass(frozen=True)
class AgentRequest:
    agent_id: str
    prompt: str
    workdir: Path
    timeout: timedelta
    title: str
    attachments: tuple[Path, ...] = ()
    model: str | None = None
    session: str | None = None  # resume an earlier session (contract repair re-prompt)
    env: Mapping[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class AgentResult:
    status: AgentStatus
    final_text: str
    raw_log_path: Path | None = None
    session_id: str | None = None
    exit_code: int = 0
    steps: int = 0
    tool_calls: int = 0
    tokens_out: int = 0
    tokens_out_max: int = 0
    peak_context: int = 0
    subagent_calls: int = 0
    engine_version: str = ""
    error: str = ""

    @property
    def ok(self) -> bool:
        return self.status == "ok"


class AgentEngine(Protocol):
    name: str

    def run(self, request: AgentRequest) -> AgentResult: ...
