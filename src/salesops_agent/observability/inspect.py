"""Read logs and traces back for people: ``salesops-agent runs`` and ``salesops-agent trace``."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any


def read_runs(logs_dir: Path) -> list[dict[str, Any]]:
    path = logs_dir / "runs.jsonl"
    if not path.exists():
        return []
    runs = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            try:
                runs.append(json.loads(line))
            except ValueError:
                continue  # a torn line must not hide the rest of the log
    return runs


def select_runs(runs: list[dict[str, Any]], *, status: str | None = None, task: str | None = None,
                limit: int = 20) -> list[dict[str, Any]]:
    selected = [r for r in runs if (not status or r.get("status") == status)
                and (not task or (r.get("task_id") or "").startswith(task))]
    return selected[-limit:]


def render_runs(runs: list[dict[str, Any]]) -> str:
    if not runs:
        return "No runs found."
    lines = [f"{'time (UTC)':<20} {'run_id':<34} {'status':<8} {'latency':>9} {'cost':>10}  {'guard':>5}  "
             f"{'hitl':<10} tools / failure"]
    for r in runs:
        hitl = ",".join(d.get("decision", "") for d in r.get("hitl", [])) or "-"
        detail = r.get("failure_reason") or ", ".join(r.get("tools_called", [])) or "-"
        cost = r.get("estimated_cost_usd")
        lines.append(f"{r.get('timestamp', '')[:19].replace('T', ' '):<20} {r['run_id']:<34} {r['status']:<8} "
                     f"{r.get('latency_ms', 0):>7.0f}ms {('$%.6f' % cost) if cost is not None else 'n/a':>10}  "
                     f"{r.get('guardrail_interventions', 0):>5}  {hitl:<10} {detail[:90]}")
    return "\n".join(lines)


def resolve_trace(ref: str, logs_dir: Path, traces_dir: Path) -> Path | None:
    """Accept a run ID, a trace path, 'last' or 'last-failed'."""
    if ref in ("last", "last-failed"):
        runs = read_runs(logs_dir)
        if ref == "last-failed":
            runs = [r for r in runs if r.get("status") == "failed"]
        if not runs:
            return None
        ref = runs[-1]["run_id"]
    candidate = Path(ref)
    if candidate.suffix == ".json" and candidate.exists():
        return candidate
    path = traces_dir / f"{ref}.json"
    return path if path.exists() else None


def render_trace(trace: dict[str, Any]) -> str:
    """A readable timeline: header, versions, every event with its timing, summary, and the failure (if any)."""
    v = trace.get("versions", {})
    usage = trace.get("usage", {})
    lines = [
        f"RUN {trace['run_id']}  status={trace['status'].upper()}  latency={trace.get('latency_ms')} ms  "
        f"cost=${trace.get('estimated_cost_usd') or 0:.6f}  tokens={usage.get('input_tokens', 0)}/{usage.get('output_tokens', 0)}",
        f"task: {trace.get('task_id') or '-'}   started: {trace.get('started_at')}",
        f"input: {trace.get('input')}",
        f"versions: model={v.get('model')} prompt={v.get('prompt')} config={v.get('config_version')} "
        f"toolset={v.get('toolset')} policy={v.get('policy')} schemas={v.get('schemas')}",
        "",
        "TIMELINE",
    ]
    for e in trace.get("events", []):
        lines.append(_render_event(e))
    s = trace.get("summary", {})
    lines += ["", "SUMMARY",
              f"  llm calls: {s.get('llm_calls', 0)}   tools requested: {', '.join(s.get('tools_requested', [])) or '-'}",
              f"  tools executed: {', '.join(s.get('tools_executed', [])) or '-'}   "
              f"tools blocked: {', '.join(s.get('tools_blocked', [])) or '-'}",
              f"  guardrail interventions: {len(s.get('guardrail_interventions', []))}   "
              f"approvals: {', '.join(h['decision'] + ' by ' + str(h['decided_by']) for h in s.get('hitl', [])) or '-'}",
              f"  redactions applied to this trace: {trace.get('redaction', {}).get('applied', 0)} "
              f"{trace.get('redaction', {}).get('by_rule', {}) or ''}"]
    if trace.get("status") == "failed":
        lines += ["", "FAILURE", f"  {trace.get('error')}"]
        for err in s.get("errors", []):
            lines.append(f"  - {err['type']}: {err.get('error_type')}: {str(err.get('message'))[:300]}")
        lines.append("  The events above show everything the run did before it failed.")
    lines += ["", "FINAL OUTPUT", f"  {trace.get('final_output') or '(none)'}"]
    return "\n".join(lines)


def _render_event(e: dict[str, Any]) -> str:
    t = e["type"]
    when = f"{e['elapsed_ms']:>8.0f}ms" if "elapsed_ms" in e else " " * 10
    pad = f"  {e['seq']:>3} {when}  "
    if t == "setup":
        return f"{pad}setup     {e.get('stage'):<20} {e.get('status')}" + (f"  {e.get('duration_ms')} ms" if e.get("duration_ms") is not None else "")
    if t == "guardrail":
        extra = f" tool={e['tool']}" if e.get("tool") else ""
        cats = f" {e.get('categories')}" if e.get("categories") else ""
        fields = f" redacted={e.get('redacted_fields')}" if e.get("redacted_fields") else ""
        return f"{pad}guardrail {e.get('stage')}: {e.get('action').upper()}{extra}{cats}{fields}"
    if t == "llm_call":
        calls = ", ".join(f"{c['name']}({json.dumps(c.get('args', {}))[:80]})" for c in e.get("tool_calls", []))
        body = f"-> {calls}" if calls else f"-> answer: {str(e.get('content', ''))[:100]!r}"
        return f"{pad}llm_call  {e.get('duration_ms')} ms, {e.get('input_tokens')}/{e.get('output_tokens')} tokens {body}"
    if t == "tool_result":
        state = "BLOCKED" if e.get("blocked") else e.get("status", "")
        return f"{pad}tool      {e.get('tool')} {state} in {e.get('duration_ms')} ms: {str(e.get('output_preview', ''))[:110]}"
    if t == "approval_requested":
        s = e.get("summary", {})
        return f"{pad}approval  REQUESTED {e.get('approval_id')} for {e.get('action')} to={s.get('to')} flags={e.get('flags') or []}"
    if t == "approval_decision":
        return f"{pad}approval  {str(e.get('decision')).upper()} by {e.get('decided_by')} ({e.get('reason')})"
    if t in ("error", "llm_error", "tool_error"):
        return f"{pad}{t.upper():<9} {e.get('error_type')}: {str(e.get('message') or e.get('error'))[:200]}"
    detail = {k: v for k, v in e.items() if k not in ("seq", "type", "ts", "elapsed_ms")}
    return f"{pad}{t:<9} {json.dumps(detail, default=str)[:140]}"
