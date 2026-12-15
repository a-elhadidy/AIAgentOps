"""Local run traces.

A ``RunTrace`` records one agent run as an ordered list of events (LLM turns,
tool calls, tool results, errors) plus the versions of everything that shaped
the run (config, prompt, toolset, model). It is written to
``traces/<run_id>.json`` so a failed or surprising run can be debugged later.
"""

from __future__ import annotations

import json
import time
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


# Bump when the trace file layout changes, so old traces can still be read correctly.
TRACE_SCHEMA_VERSION = "1.0.0"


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
    started_at: str = field(default_factory=utc_now)
    ended_at: str | None = None
    status: str = "running"
    final_output: str | None = None
    error: str | None = None
    latency_ms: float | None = None
    usage: dict[str, int] = field(default_factory=dict)
    estimated_cost_usd: float | None = None
    events: list[dict[str, Any]] = field(default_factory=list)
    _t0: float = field(default_factory=time.perf_counter, repr=False)

    def add_event(self, event_type: str, *, timed: bool = True, **data: Any) -> None:
        """Append an event. Pass ``timed=False`` for events reconstructed after the
        fact (e.g. from the message history), whose wall-clock time is not meaningful."""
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

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data.pop("_t0", None)
        return data

    def write(self, traces_dir: Path) -> Path:
        traces_dir.mkdir(parents=True, exist_ok=True)
        path = traces_dir / f"{self.run_id}.json"
        path.write_text(json.dumps(self.to_dict(), indent=2, default=str), encoding="utf-8")
        return path
