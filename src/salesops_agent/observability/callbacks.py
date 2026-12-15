"""Live trace capture: a LangChain callback handler that records the run as it happens.

Each LLM call is recorded with its duration, tokens and requested tool calls,
and each tool execution with its duration, status and output. Events are
written into the ``RunTrace`` immediately, so a run that fails midway (timeout,
recursion limit, provider error) keeps everything up to the failure, including
the tokens and cost spent so far. Guardrail and approval events are added by the
middleware and the HITL gate at the moment they decide.
"""

from __future__ import annotations

import json
import threading
import time
from typing import Any
from uuid import UUID

from langchain_core.callbacks import BaseCallbackHandler
from langchain_core.messages import AIMessage, ToolMessage
from langchain_core.outputs import LLMResult

from .tracing import RunTrace

PREVIEW_CHARS = 2000


class TraceCallbackHandler(BaseCallbackHandler):
    """Writes llm_call / llm_error / tool_result / tool_error events into a RunTrace."""

    raise_error = False  # tracing must never break a run

    def __init__(self, trace: RunTrace):
        self.trace = trace
        self.input_tokens = 0
        self.output_tokens = 0
        self.llm_calls = 0
        self.tool_calls: list[dict[str, Any]] = []  # every tool call the model requested
        self._starts: dict[UUID, tuple[float, str | None]] = {}
        self._lock = threading.Lock()

    # ---- LLM -----------------------------------------------------------------------------
    def on_chat_model_start(self, serialized: dict[str, Any], messages: Any, *, run_id: UUID, **kwargs: Any) -> None:
        self._starts[run_id] = (time.perf_counter(), None)

    def on_llm_end(self, response: LLMResult, *, run_id: UUID, **kwargs: Any) -> None:
        start, _ = self._starts.pop(run_id, (time.perf_counter(), None))
        message = _first_message(response)
        usage = (getattr(message, "usage_metadata", None) or {}) if message is not None else {}
        calls = [{"id": c.get("id"), "name": c["name"], "args": c.get("args", {})}
                 for c in (getattr(message, "tool_calls", None) or [])]
        with self._lock:
            self.llm_calls += 1
            self.input_tokens += usage.get("input_tokens", 0)
            self.output_tokens += usage.get("output_tokens", 0)
            self.tool_calls.extend(calls)
        self.trace.add_event(
            "llm_call",
            duration_ms=_ms(start),
            input_tokens=usage.get("input_tokens", 0),
            output_tokens=usage.get("output_tokens", 0),
            tool_calls=calls,
            content=_text(getattr(message, "content", "")) if message is not None else "",
        )

    def on_llm_error(self, error: BaseException, *, run_id: UUID, **kwargs: Any) -> None:
        start, _ = self._starts.pop(run_id, (time.perf_counter(), None))
        self.trace.add_event("llm_error", duration_ms=_ms(start), error_type=type(error).__name__, message=str(error))

    # ---- tools ---------------------------------------------------------------------------
    def on_tool_start(self, serialized: dict[str, Any], input_str: str, *, run_id: UUID, **kwargs: Any) -> None:
        self._starts[run_id] = (time.perf_counter(), (serialized or {}).get("name"))

    def on_tool_end(self, output: Any, *, run_id: UUID, **kwargs: Any) -> None:
        start, name = self._starts.pop(run_id, (time.perf_counter(), None))
        content = output.content if isinstance(output, ToolMessage) else output
        text = _text(content)
        self.trace.add_event(
            "tool_result",
            tool=getattr(output, "name", None) or name,
            tool_call_id=getattr(output, "tool_call_id", None),
            duration_ms=_ms(start),
            status=getattr(output, "status", "success"),
            blocked=is_blocked(text),
            output_preview=text[:PREVIEW_CHARS],
            output_chars=len(text),
        )

    def on_tool_error(self, error: BaseException, *, run_id: UUID, **kwargs: Any) -> None:
        start, name = self._starts.pop(run_id, (time.perf_counter(), None))
        self.trace.add_event("tool_error", tool=name, duration_ms=_ms(start),
                             error_type=type(error).__name__, error=str(error))


def is_blocked(output: str) -> bool:
    """True if a tool result is an explicit guardrail or HITL block."""
    if '"status": "blocked"' not in output[:40]:
        return False
    try:
        return json.loads(output).get("status") == "blocked"
    except ValueError:
        return False


def _first_message(response: LLMResult) -> AIMessage | None:
    try:
        return response.generations[0][0].message  # type: ignore[attr-defined]
    except (IndexError, AttributeError):
        return None


def _text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(part.get("text", "") if isinstance(part, dict) else str(part) for part in content)
    return json.dumps(content, default=str)


def _ms(start: float) -> float:
    return round((time.perf_counter() - start) * 1000, 1)
