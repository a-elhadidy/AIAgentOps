"""Local run traces: ``traces/<run_id>.json``.

A ``RunTrace`` records one agent run as an ordered, timestamped list of events,
captured live as they happen:

    setup (one per build stage), run_started, guardrail (input), task_scope, hitl_mode,
    llm_call (duration, tokens, requested tool calls), guardrail (tool),
    approval_requested / approval_decision, tool_result (duration, output),
    llm_error / tool_error / error, and guardrail (output).

It also records the versions of everything that shaped the run (config, prompt,
toolset, policy, model) and a ``summary`` for quick reading. Everything passes
through the ``Redactor`` when the trace is written, so nothing reaches disk
unredacted.
"""

from __future__ import annotations

import json
import threading
import time
import uuid
from dataclasses import dataclass, field, fields
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .redaction import Redactor

# 2.0.0: live events (llm_call, tool_result with durations), summary, redaction stats.
TRACE_SCHEMA_VERSION = "2.0.0"


def new_run_id() -> str:
    """Sortable, unique run ID: UTC timestamp plus a short random suffix."""
    return f"run_{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}_{uuid.uuid4().hex[:8]}"


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass
class RunTrace:
    run_id: str
    input: str
    versions: dict[str, Any]
    trace_schema_version: str = TRACE_SCHEMA_VERSION
    task_id: str | None = None
    started_at: str = field(default_factory=utc_now)
    ended_at: str | None = None
    status: str = "running"
    final_output: str | None = None
    error: str | None = None
    latency_ms: float | None = None
    usage: dict[str, int] = field(default_factory=dict)
    estimated_cost_usd: float | None = None
    summary: dict[str, Any] = field(default_factory=dict)
    redaction: dict[str, Any] = field(default_factory=dict)
    events: list[dict[str, Any]] = field(default_factory=list)
    _t0: float = field(default_factory=time.perf_counter, repr=False)
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def add_event(self, event_type: str, *, timed: bool = True, **data: Any) -> None:
        """Append an event. ``timed=False`` for events whose wall-clock time is not meaningful here
        (setup stages, which carry their own durations)."""
        with self._lock:  # tools may run in parallel threads
            event: dict[str, Any] = {"seq": len(self.events) + 1, "type": event_type}
            if timed:
                event["ts"] = utc_now()
                event["elapsed_ms"] = round((time.perf_counter() - self._t0) * 1000, 1)
            event.update(data)
            self.events.append(event)

    def finish(self, status: str, final_output: str | None = None, error: str | None = None) -> None:
        self.status = status
        self.final_output = final_output
        self.error = error
        self.ended_at = utc_now()
        self.latency_ms = round((time.perf_counter() - self._t0) * 1000, 1)
        self.summary = self._summarize()

    def _summarize(self) -> dict[str, Any]:
        guardrails = [e for e in self.events if e["type"] == "guardrail"]
        requested = [c["name"] for e in self.events if e["type"] == "llm_call" for c in e.get("tool_calls", [])]
        return {
            "llm_calls": sum(1 for e in self.events if e["type"] == "llm_call"),
            "tools_requested": requested,
            "tools_executed": [e["tool"] for e in self.events if e["type"] == "tool_result" and not e.get("blocked")],
            "tools_blocked": [e["tool"] for e in self.events if e["type"] == "tool_result" and e.get("blocked")],
            "guardrail_interventions": [
                {"stage": e["stage"], "action": e["action"], "categories": e.get("categories", []),
                 **({"tool": e["tool"]} if e.get("tool") else {})}
                for e in guardrails if e.get("action") != "allow" or e.get("redacted_fields")],
            "hitl": [{"approval_id": e.get("approval_id"), "action": e.get("action"), "decision": e.get("decision"),
                      "decided_by": e.get("decided_by")} for e in self.events if e["type"] == "approval_decision"],
            "errors": [{"type": e["type"], "error_type": e.get("error_type"), "message": e.get("message") or e.get("error")}
                       for e in self.events if e["type"] in ("error", "llm_error", "tool_error")],
        }

    def to_dict(self) -> dict[str, Any]:
        with self._lock:
            return {f.name: getattr(self, f.name) for f in fields(self) if not f.name.startswith("_")}

    def write(self, traces_dir: Path, redactor: "Redactor | None" = None) -> Path:
        """Write the trace. With a redactor, every field passes through it first."""
        from .redaction import Redactor, redact_trace
        redactor = redactor.fresh() if redactor else Redactor()  # secrets and emails redacted even without a policy
        data = redact_trace(self.to_dict(), redactor)
        data["redaction"] = {"applied": redactor.stats()["total"], "by_rule": redactor.stats()["by_rule"]}
        traces_dir.mkdir(parents=True, exist_ok=True)
        path = traces_dir / f"{self.run_id}.json"
        path.write_text(json.dumps(data, indent=2, default=str), encoding="utf-8")
        return path
