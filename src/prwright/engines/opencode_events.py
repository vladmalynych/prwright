"""Tolerant parser for the NDJSON stream of `opencode run --format json` (SPEC 3.7, R-ENG-2).

The parser is pure: it never touches the filesystem or a process. The engine feeds it
one stdout line at a time and asks for a `ParsedRun` summary once the process exits.
Event shapes follow OpenCode v2.4.3 (`packages/cli/src/run/noninteractive.ts`).
"""

from __future__ import annotations

import json
from collections import deque
from dataclasses import dataclass
from typing import Any

TAIL_LINES = 20
LOG_LINE_MAX_CHARS = 120
_INPUT_KEYS = ("command", "filePath", "path", "pattern", "id", "agent")  # R-ENG-2 step 8
_SUBAGENT_TOOL = "subagent"


@dataclass(frozen=True)
class ParsedRun:
    """Everything the engine needs from one OpenCode event stream."""

    session_id: str | None
    error: str | None
    final_reason: str | None
    final_text: str
    steps: int
    tool_calls: int
    tokens_out: int
    tokens_out_max: int
    peak_context: int
    subagent_calls: int
    tail: tuple[str, ...]


def _as_dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _as_int(value: Any) -> int:
    if isinstance(value, bool):
        return 0
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    return 0


def _as_str(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None


def describe_error(error: Any) -> str:
    """Render an `error` payload in either known shape (R-ENG-2 step 3).

    v2.4.3 emits `{type, message}`; older docs show `{name, data: {message}}`.
    """
    payload = _as_dict(error)
    kind = _as_str(payload.get("type")) or _as_str(payload.get("name"))
    message = _as_str(payload.get("message")) or _as_str(
        _as_dict(payload.get("data")).get("message")
    )
    if kind and message:
        return f"{kind}: {message}"
    return message or kind or "unknown error"


class OpenCodeEventParser:
    """Accumulates R-ENG-2 facts from a stream of NDJSON lines.

    Lines that are not JSON objects and unknown `type` values are ignored, as jq's
    `fromjson?` did in the bash workflows (step 1). `retry` and `background_wait` are
    progress events and carry nothing the summary needs (step 6).
    """

    def __init__(self, workdir: str | None = None) -> None:
        # Paths under the workdir are shown relative to it in live log lines.
        self._workdir = workdir.rstrip("/") if workdir else None
        self._session_id: str | None = None
        self._error: str | None = None
        self._final: dict[str, Any] | None = None
        self._texts: dict[str, list[str]] = {}
        self._steps = 0
        self._tool_calls = 0
        self._tokens_out = 0
        self._tokens_out_max = 0
        self._peak_context = 0
        self._subagent_calls = 0
        self._tail: deque[str] = deque(maxlen=TAIL_LINES)

    def feed(self, line: str) -> str | None:
        """Consume one stdout line; return a human log line for `tool_use` events."""
        stripped = line.strip()
        if not stripped:
            return None
        self._tail.append(stripped)
        try:
            event = json.loads(stripped)
        except ValueError:
            return None
        if not isinstance(event, dict):
            return None

        part = _as_dict(event.get("part"))
        session = _as_str(event.get("sessionID")) or _as_str(part.get("sessionID"))
        if self._session_id is None and session is not None:
            self._session_id = session  # step 2: the root session is the first one seen
        in_root = session is None or session == self._session_id

        kind = event.get("type")
        if kind == "error":
            self._on_error(event)
        elif kind == "text":
            self._on_text(part)
        elif kind == "step_finish" and in_root:
            self._on_step_finish(part)
        elif kind == "tool_use" and in_root:
            return self._on_tool_use(part)
        return None

    def summary(self) -> ParsedRun:
        """Return the facts gathered so far (R-ENG-2 steps 3-7)."""
        final = self._final or {}
        message_id = _as_str(final.get("messageID"))
        final_text = "".join(self._texts.get(message_id, [])) if message_id else ""
        return ParsedRun(
            session_id=self._session_id,
            error=self._error,
            final_reason=_as_str(final.get("reason")),
            final_text=final_text,
            steps=self._steps,
            tool_calls=self._tool_calls,
            tokens_out=self._tokens_out,
            tokens_out_max=self._tokens_out_max,
            peak_context=self._peak_context,
            subagent_calls=self._subagent_calls,
            tail=tuple(self._tail),
        )

    # -- event handlers -------------------------------------------------------------

    def _on_error(self, event: dict[str, Any]) -> None:
        if self._error is None:  # keep the first error: later ones are usually fallout
            self._error = describe_error(event.get("error"))

    def _on_text(self, part: dict[str, Any]) -> None:
        message_id = _as_str(part.get("messageID"))
        text = part.get("text")
        if message_id and isinstance(text, str):
            self._texts.setdefault(message_id, []).append(text)

    def _on_step_finish(self, part: dict[str, Any]) -> None:
        self._final = part
        self._steps += 1
        tokens = _as_dict(part.get("tokens"))
        out = _as_int(tokens.get("output")) + _as_int(tokens.get("reasoning"))
        context = _as_int(tokens.get("input")) + _as_int(_as_dict(tokens.get("cache")).get("read"))
        self._tokens_out += out
        self._tokens_out_max = max(self._tokens_out_max, out)
        self._peak_context = max(self._peak_context, context)

    def _on_tool_use(self, part: dict[str, Any]) -> str:
        self._tool_calls += 1
        tool = _as_str(part.get("tool")) or "tool"
        if tool == _SUBAGENT_TOOL:
            self._subagent_calls += 1
        state = _as_dict(part.get("state"))
        inputs = _as_dict(state.get("input"))
        detail = next((str(inputs[k]) for k in _INPUT_KEYS if inputs.get(k)), "")
        if self._workdir:
            detail = detail.removeprefix(f"cd {self._workdir} && ")
            detail = detail.replace(f"{self._workdir}/", "")
        line = f"{tool} {detail}".strip().replace("\n", " ")[:LOG_LINE_MAX_CHARS]
        if state.get("status") == "error":
            line += " (error)"
        return line
