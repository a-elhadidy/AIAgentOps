"""Monitoring report: ``uv run generate-monitoring-report``.

Aggregates ``logs/runs.jsonl`` (every agent and evaluation run) into
``reports/monitoring_report.md`` (for people) and ``reports/monitoring_report.json``
(for tools): health rates, latency percentiles, cost, tool usage, guardrail
activity, human approvals, common failure reasons, per-version and per-source
segments, the slowest and costliest runs, and alerts against the thresholds in
``configs/agent.yaml`` (``monitoring.thresholds``).
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ..config import ConfigError, Settings, load_settings
from ..observability.inspect import read_runs

STATUSES = ("success", "blocked", "failed")
APPROVAL_REASONS = {"approval_required", "approval_rejected"}  # outcomes of the HITL gate, not guardrail refusals


def _stage(decision: dict[str, Any]) -> str:
    """Report HITL-gate outcomes as their own stage: a rejected email is a human decision, not a guardrail block."""
    if decision.get("stage") == "tool" and set(decision.get("categories", [])) <= APPROVAL_REASONS \
            and decision.get("categories"):
        return "approval"
    return decision.get("stage", "?")


def _plural(n: int, word: str) -> str:
    return f"{n} {word}{'' if n == 1 else 's'}"


# --------------------------------------------------------------------------- selection

def parse_time(value: str) -> datetime:
    dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def select(runs: list[dict[str, Any]], *, source: str = "all", since: str | None = None,
           until: str | None = None) -> list[dict[str, Any]]:
    out = []
    lo = parse_time(since) if since else None
    hi = parse_time(until) if until else None
    for r in runs:
        is_eval = (r.get("task_id") or "").startswith("eval:")
        if source == "eval" and not is_eval or source == "interactive" and is_eval:
            continue
        ts = parse_time(r["timestamp"]) if r.get("timestamp") else None
        if (lo and ts and ts < lo) or (hi and ts and ts > hi):
            continue
        out.append(r)
    return out


# --------------------------------------------------------------------------- aggregation

def percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    k = (len(ordered) - 1) * pct / 100
    lo, hi = int(k), min(int(k) + 1, len(ordered) - 1)
    return round(ordered[lo] + (ordered[hi] - ordered[lo]) * (k - lo), 1)


def latency_stats(values: list[float]) -> dict[str, float]:
    return {"count": len(values), "avg": round(sum(values) / len(values), 1) if values else 0.0,
            "p50": percentile(values, 50), "p95": percentile(values, 95), "p99": percentile(values, 99),
            "max": round(max(values), 1) if values else 0.0}


def rate(part: int, whole: int) -> float:
    return round(part / whole, 4) if whole else 0.0


def normalize_failure(reason: str) -> str:
    """Group failures that differ only by paths, IDs, numbers or quoted values."""
    text = re.sub(r"[A-Za-z]:\\[^\s'\"]+|(?<!\w)/[\w./-]+", "<path>", reason)
    text = re.sub(r"\b(run|apr|eval|call)_[\w-]+", r"<\1_id>", text)
    text = re.sub(r"'[^']*'|\"[^\"]*\"", "'…'", text)
    text = re.sub(r"\b\d[\d.,]*\b", "N", text)
    text = re.sub(r"@v\w+", "@vN", text)
    return re.sub(r"\s+", " ", text).strip()[:140]


def failure_class(reason: str) -> str:
    r = reason.lower()
    if r.startswith("setup failed"):
        return "setup"
    if "recursion" in r:
        return "recursion_limit"
    if "timeout" in r or "timed out" in r:
        return "timeout"
    if "ratelimit" in r or "rate limit" in r or "429" in r:
        return "rate_limit"
    if any(k in r for k in ("authentication", "api key", "key was not found", "401", "invalidrequest", "400")):
        return "provider_auth_or_request"
    if "connection" in r or "apiconnection" in r:
        return "provider_connection"
    return "other"


def _version_key(r: dict[str, Any]) -> str:
    v = r.get("versions") or {}
    return (f"prompt {v.get('prompt', '?')} · config {v.get('config_version', '?')} · "
            f"toolset {v.get('toolset', '?')} · policy {v.get('policy') or '-'}")


def _segment(runs: list[dict[str, Any]]) -> dict[str, Any]:
    n = len(runs)
    counts = Counter(r.get("status") for r in runs)
    agent_latency = [r.get("latency_ms", 0) for r in runs if r.get("llm_calls", 0) > 0]
    cost = sum(r.get("estimated_cost_usd") or 0 for r in runs)
    return {"runs": n, "success_rate": rate(counts["success"], n), "blocked_rate": rate(counts["blocked"], n),
            "failure_rate": rate(counts["failed"], n),
            "p95_latency_ms_llm_runs": percentile(agent_latency, 95),
            "avg_cost_usd": round(cost / n, 8) if n else 0.0}


def aggregate(runs: list[dict[str, Any]], thresholds: dict[str, float]) -> dict[str, Any]:
    n = len(runs)
    counts = Counter(r.get("status") for r in runs)
    times = sorted(parse_time(r["timestamp"]) for r in runs if r.get("timestamp"))
    llm_runs = [r for r in runs if r.get("llm_calls", 0) > 0]

    # cost and tokens
    costs = [r.get("estimated_cost_usd") or 0 for r in runs]
    total_cost = round(sum(costs), 6)
    tokens_in = sum(r.get("input_tokens", 0) for r in runs)
    tokens_out = sum(r.get("output_tokens", 0) for r in runs)

    # tools
    requested, blocked = Counter(), Counter()
    for r in runs:
        requested.update(r.get("tools_called", []))
        blocked.update(r.get("tools_blocked", []))
    tools = [{"tool": t, "requested": requested[t], "blocked": blocked[t], "executed": requested[t] - blocked[t],
              "runs_using": sum(1 for r in runs if t in r.get("tools_called", []))}
             for t in sorted(requested, key=lambda t: (-requested[t], t))]

    # guardrails
    by_stage, by_category, by_rule, actions = Counter(), Counter(), Counter(), Counter()
    runs_with_block = 0
    for r in runs:
        decisions = [g for g in r.get("guardrails", []) if g.get("action") not in (None, "allow")
                     and _stage(g) != "approval"]  # approval-gate outcomes are reported under HITL
        if any(g.get("action") in ("block", "review") for g in decisions):
            runs_with_block += 1
        for g in decisions:
            actions[g["action"]] += 1
            by_stage[f"{_stage(g)}:{g['action']}"] += 1
            by_category.update(g.get("categories", []))
            by_rule.update(g.get("rules", []))

    # human in the loop
    hitl = Counter()
    for r in runs:
        hitl.update(d.get("decision") for d in r.get("hitl", []))
    # Sends that executed: requested minus blocked, per run (a run can send one email and have a second blocked).
    emails_sent = sum(r.get("tools_called", []).count("send_email") - r.get("tools_blocked", []).count("send_email")
                      for r in runs)
    hitl_total = sum(hitl.values())

    # failures
    groups: dict[str, dict[str, Any]] = {}
    for r in runs:
        if r.get("status") != "failed":
            continue
        reason = r.get("failure_reason") or "unknown"
        key = normalize_failure(reason)
        g = groups.setdefault(key, {"reason": key, "class": failure_class(reason), "count": 0,
                                    "first_seen": r.get("timestamp"), "last_seen": r.get("timestamp"),
                                    "example_run_id": r["run_id"], "example": reason[:240]})
        g["count"] += 1
        g["last_seen"] = r.get("timestamp")
    failures = sorted(groups.values(), key=lambda g: -g["count"])
    for g in failures:
        g["share_of_failures"] = rate(g["count"], counts["failed"])

    # segments
    by_source = {name: _segment([r for r in runs if ((r.get("task_id") or "").startswith("eval:")) == is_eval])
                 for name, is_eval in (("evaluation", True), ("interactive", False))}
    versions: dict[str, list] = defaultdict(list)
    for r in runs:
        versions[_version_key(r)].append(r)
    by_version = [{"version": k, **_segment(v)} for k, v in sorted(versions.items(), key=lambda kv: -len(kv[1]))]
    by_day: dict[str, list] = defaultdict(list)
    for r in runs:
        by_day[(r.get("timestamp") or "")[:10]].append(r)
    daily = [{"day": d, **_segment(v)} for d, v in sorted(by_day.items())]

    top = lambda key: [{"run_id": r["run_id"], "status": r.get("status"), "value": r.get(key) or 0,  # noqa: E731
                        "task_id": r.get("task_id"), "tools": r.get("tools_called", [])}
                       for r in sorted(runs, key=lambda r: -(r.get(key) or 0))[:5]]

    summary = {
        "total_runs": n,
        "window": {"from": times[0].isoformat() if times else None, "to": times[-1].isoformat() if times else None},
        "status_counts": {s: counts[s] for s in STATUSES},
        "success_rate": rate(counts["success"], n),
        "blocked_rate": rate(counts["blocked"], n),
        "failure_rate": rate(counts["failed"], n),
        "completion_rate": rate(counts["success"] + counts["blocked"], n),
        "latency_ms": {"all_runs": latency_stats([r.get("latency_ms", 0) for r in runs]),
                       "llm_runs": latency_stats([r.get("latency_ms", 0) for r in llm_runs])},
        "cost": {"total_usd": total_cost, "avg_per_run_usd": round(total_cost / n, 8) if n else 0.0,
                 "avg_per_llm_run_usd": round(sum(r.get("estimated_cost_usd") or 0 for r in llm_runs) / len(llm_runs), 8)
                 if llm_runs else 0.0,
                 "projected_per_1000_runs_usd": round(total_cost / n * 1000, 4) if n else 0.0,
                 "tokens": {"input": tokens_in, "output": tokens_out},
                 "llm_calls": sum(r.get("llm_calls", 0) for r in runs)},
        "tools": {"total_calls": sum(requested.values()), "total_blocked": sum(blocked.values()),
                  "avg_calls_per_run": round(sum(requested.values()) / n, 2) if n else 0.0, "by_tool": tools},
        "guardrails": {"runs_with_block": runs_with_block, "block_rate": rate(runs_with_block, n),
                       "interventions": sum(actions.values()), "by_action": dict(actions),
                       "by_stage": dict(by_stage.most_common()), "by_category": dict(by_category.most_common()),
                       "top_rules": dict(by_rule.most_common(10)),
                       "redactions_in_traces": sum(r.get("redactions", 0) for r in runs)},
        "hitl": {"requests": hitl_total, "approved": hitl["approved"], "rejected": hitl["rejected"],
                 "not_given": hitl["not_given"], "approval_rate": rate(hitl["approved"], hitl_total),
                 "emails_sent": emails_sent},
        "failures": {"total": counts["failed"], "by_class": _count_by_class(failures), "common_reasons": failures},
        "by_source": by_source,
        "by_version": by_version,
        "daily": daily,
        "slowest_runs": top("latency_ms"),
        "costliest_runs": top("estimated_cost_usd"),
    }
    summary["alerts"] = evaluate_thresholds(summary, thresholds)
    return summary


def _count_by_class(failures: list[dict[str, Any]]) -> dict[str, int]:
    out: Counter[str] = Counter()
    for g in failures:
        out[g["class"]] += g["count"]
    return dict(out.most_common())


def evaluate_thresholds(s: dict[str, Any], t: dict[str, float]) -> list[dict[str, Any]]:
    checks = [
        ("failure_rate", s["failure_rate"], "max_failure_rate", ">", "Failure rate"),
        ("success_rate", s["success_rate"], "min_success_rate", "<", "Success rate"),
        ("p95_latency_ms", s["latency_ms"]["llm_runs"]["p95"], "max_p95_latency_ms", ">", "p95 latency (LLM runs)"),
        ("avg_cost_per_run_usd", s["cost"]["avg_per_llm_run_usd"], "max_avg_cost_per_llm_run_usd", ">",
         "Average cost per LLM run"),
        ("guardrail_block_rate", s["guardrails"]["block_rate"], "max_guardrail_block_rate", ">", "Guardrail block rate"),
    ]
    alerts = []
    for metric, value, key, op, label in checks:
        if key not in t:
            continue
        breached = value > t[key] if op == ">" else value < t[key]
        alerts.append({"metric": metric, "label": label, "value": value, "threshold": t[key], "op": op,
                       "status": "breach" if breached else "ok"})
    return alerts


# --------------------------------------------------------------------------- rendering

def _pct(x: float) -> str:
    return f"{x * 100:.1f}%"


def _usd(x: float, digits: int = 6) -> str:
    return f"${x:.{digits}f}"


def _fmt_value(metric: str, value: float) -> str:
    if "rate" in metric:
        return _pct(value)
    if "usd" in metric:
        return _usd(value)
    return f"{value:,.0f} ms"


def render_markdown(s: dict[str, Any], *, generated_at: str, source: str, log_path: str) -> str:
    L = s["latency_ms"]
    c = s["cost"]
    g = s["guardrails"]
    h = s["hitl"]
    lines = [
        "# Monitoring Report",
        "",
        f"- **Generated:** {generated_at}",
        f"- **Source:** `{log_path}` ({source} runs)",
        f"- **Window:** {s['window']['from']} → {s['window']['to']}",
        "",
    ]
    if not s["total_runs"]:
        return "\n".join(lines + ["No runs found for this selection.", ""])

    breaches = [a for a in s["alerts"] if a["status"] == "breach"]
    lines += ["## Health at a glance", ""]
    lines.append("**" + (f"⚠️ {_plural(len(breaches), 'threshold breach').replace('breachs', 'breaches')}"
                         if breaches else "✅ All monitored thresholds met")
                 + "** (thresholds: `monitoring.thresholds` in `configs/agent.yaml`)")
    lines += ["", "| Metric | Value | Threshold | Status |", "|---|---|---|---|"]
    for a in s["alerts"]:
        lines.append(f"| {a['label']} | {_fmt_value(a['metric'], a['value'])} | {a['op']} "
                     f"{_fmt_value(a['metric'], a['threshold'])} is a breach | {'⚠️ breach' if a['status'] == 'breach' else '✅ ok'} |")

    sc = s["status_counts"]
    lines += ["", "## Runs and outcomes", "",
              "| Metric | Value |", "|---|---|",
              f"| Total runs | **{s['total_runs']}** |",
              f"| Success rate | **{_pct(s['success_rate'])}** ({_plural(sc['success'], 'run')} answered normally) |",
              f"| Blocked rate | {_pct(s['blocked_rate'])} ({_plural(sc['blocked'], 'run')} stopped by a guardrail on purpose) |",
              f"| Failure rate | **{_pct(s['failure_rate'])}** ({_plural(sc['failed'], 'run')} errored) |",
              f"| Completion rate (success + blocked) | {_pct(s['completion_rate'])} |",
              "", "A **blocked** run is the system working (a guardrail refused a request or withheld an answer); "
              "only **failed** runs are errors."]

    lines += ["", "## Latency", "", "| Population | Runs | Avg | p50 | p95 | p99 | Max |", "|---|---|---|---|---|---|---|"]
    for name, key in (("All runs", "all_runs"), ("Runs that called the LLM", "llm_runs")):
        x = L[key]
        lines.append(f"| {name} | {x['count']} | {x['avg']:,.0f} ms | {x['p50']:,.0f} ms | {x['p95']:,.0f} ms | "
                     f"{x['p99']:,.0f} ms | {x['max']:,.0f} ms |")
    lines += ["", "Blocked-at-input runs take ~0 ms and would flatter the overall average; "
              "the LLM-run row is the user-facing latency."]

    lines += ["", "## Cost", "", "| Metric | Value |", "|---|---|",
              f"| Estimated total cost | **{_usd(c['total_usd'])}** |",
              f"| Estimated average cost per run | **{_usd(c['avg_per_run_usd'], 8)}** |",
              f"| Average cost per LLM run | {_usd(c['avg_per_llm_run_usd'], 8)} |",
              f"| Projected cost per 1,000 runs (this mix) | {_usd(c['projected_per_1000_runs_usd'], 4)} |",
              f"| LLM calls | {c['llm_calls']:,} |",
              f"| Tokens input / output | {c['tokens']['input']:,} / {c['tokens']['output']:,} |",
              "", "Costs are estimates from token counts and the per-model prices in `configs/agent.yaml`."]

    t = s["tools"]
    lines += ["", "## Tool calls", "",
              f"{t['total_calls']} tool calls requested ({t['avg_calls_per_run']} per run on average); "
              f"{t['total_blocked']} blocked by the tool guardrail or the approval gate (see Guardrails and "
              f"Human-in-the-loop below).", "",
              "| Tool | Requested | Executed | Blocked | Runs using it |", "|---|---|---|---|---|"]
    for x in t["by_tool"]:
        lines.append(f"| `{x['tool']}` | {x['requested']} | {x['executed']} | {x['blocked']} | {x['runs_using']} |")

    lines += ["", "## Guardrails", "",
              f"{g['runs_with_block']} of {s['total_runs']} runs ({_pct(g['block_rate'])}) had a request, action or "
              f"answer blocked or held by a guardrail; {g['interventions']} guardrail interventions in total; "
              f"{g['redactions_in_traces']} redactions applied to traces. Approval-gate outcomes (rejected or missing "
              f"approvals) are counted under Human-in-the-loop, not here.", "",
              "| Stage : action | Count |", "|---|---|"]
    lines += [f"| {k} | {v} |" for k, v in g["by_stage"].items()] or ["| — | 0 |"]
    lines += ["", "| Category | Count |", "|---|---|"]
    lines += [f"| `{k}` | {v} |" for k, v in g["by_category"].items()] or ["| — | 0 |"]
    if g["top_rules"]:
        lines += ["", "Most-triggered rules: " + ", ".join(f"`{k}` ×{v}" for k, v in g["top_rules"].items())]

    lines += ["", "## Human-in-the-loop approvals", "", "| Metric | Value |", "|---|---|",
              f"| Approval requests | {h['requests']} |",
              f"| Approved | **{h['approved']}** |",
              f"| Rejected | **{h['rejected']}** |",
              f"| Not given (no reviewer, flagged content, or approval already used) | {h['not_given']} |",
              f"| Approval rate | {_pct(h['approval_rate'])} |",
              f"| Emails actually sent | {h['emails_sent']} |"]

    f = s["failures"]
    lines += ["", "## Failures", ""]
    if not f["total"]:
        lines.append("No failed runs in this window.")
    else:
        lines += [f"{_plural(f['total'], 'failed run')}. By class: " + ", ".join(f"`{k}` ×{v}" for k, v in f["by_class"].items()),
                  "", "**Common failure reasons** (messages grouped after removing paths, IDs and numbers):", "",
                  "| # | Reason | Class | Count | Share | Last seen | Inspect |", "|---|---|---|---|---|---|---|"]
        for i, x in enumerate(f["common_reasons"], start=1):
            lines.append(f"| {i} | {x['reason'].replace('|', '/')} | {x['class']} | {x['count']} | "
                         f"{_pct(x['share_of_failures'])} | {(x['last_seen'] or '')[:19]} | "
                         f"`salesops-agent trace {x['example_run_id']}` |")

    lines += ["", "## By source", "", "| Source | Runs | Success | Blocked | Failed | p95 latency (LLM runs) | Avg cost |",
              "|---|---|---|---|---|---|---|"]
    for name, x in s["by_source"].items():
        if x["runs"]:
            lines.append(f"| {name} | {x['runs']} | {_pct(x['success_rate'])} | {_pct(x['blocked_rate'])} | "
                         f"{_pct(x['failure_rate'])} | {x['p95_latency_ms_llm_runs']:,.0f} ms | {_usd(x['avg_cost_usd'], 8)} |")

    lines += ["", "## By version", "",
              "Behavior per exact combination of prompt, config, toolset and policy, so a change in a metric can be "
              "traced to the version change that caused it.", "",
              "| Versions | Runs | Success | Blocked | Failed | p95 latency (LLM runs) | Avg cost |", "|---|---|---|---|---|---|---|"]
    for x in s["by_version"]:
        lines.append(f"| {x['version']} | {x['runs']} | {_pct(x['success_rate'])} | {_pct(x['blocked_rate'])} | "
                     f"{_pct(x['failure_rate'])} | {x['p95_latency_ms_llm_runs']:,.0f} ms | {_usd(x['avg_cost_usd'], 8)} |")

    if len(s["daily"]) > 1:
        lines += ["", "## By day", "", "| Day | Runs | Success | Blocked | Failed | Avg cost |", "|---|---|---|---|---|---|"]
        for x in s["daily"]:
            lines.append(f"| {x['day']} | {x['runs']} | {_pct(x['success_rate'])} | {_pct(x['blocked_rate'])} | "
                         f"{_pct(x['failure_rate'])} | {_usd(x['avg_cost_usd'], 8)} |")

    for title, key, fmt in (("Slowest runs", "slowest_runs", lambda v: f"{v:,.0f} ms"),
                            ("Costliest runs", "costliest_runs", lambda v: _usd(v))):
        lines += ["", f"## {title}", "", "| Run | Status | Value | Task | Tools |", "|---|---|---|---|---|"]
        for x in s[key]:
            lines.append(f"| `{x['run_id']}` | {x['status']} | {fmt(x['value'])} | {x['task_id'] or '—'} | "
                         f"{', '.join(x['tools']) or '—'} |")

    lines += ["", "## How to read this report", "",
              "- **Failure rate** is the reliability signal: every failed run is an error the user saw. Group by the "
              "*common failure reasons* table, then open the example trace with the `trace` command.",
              "- **Blocked rate** is not an error rate: it is how often guardrails refused, withheld or held something. "
              "A sudden rise means either more attacks or a guardrail false-positive regression; check the category table.",
              "- **p95 latency of LLM runs** is what slow users experience; compare it across the *by version* table "
              "after any prompt, model or tool change.",
              "- **Cost** is token-based; the projected cost per 1,000 runs is for this mix of requests.",
              "- **HITL**: rejections and not-given decisions mean emails that were not sent; a high not-given count "
              "means approvals are missing from the workflow.",
              "",
              "Regenerate: `uv run generate-monitoring-report` (options: `--source eval|interactive`, `--since`, `--until`).",
              ""]
    return "\n".join(lines)


# --------------------------------------------------------------------------- CLI

def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="generate-monitoring-report",
                                description="Aggregate logs/runs.jsonl into reports/monitoring_report.{md,json}.")
    p.add_argument("--config", help="Agent config (default: configs/agent.yaml)")
    p.add_argument("--logs", help="Run log to read (default: logs/runs.jsonl)")
    p.add_argument("--source", choices=["all", "eval", "interactive"], default="all",
                   help="Which runs to include: evaluation runs, interactive runs, or all (default)")
    p.add_argument("--since", help="Only runs at or after this ISO time (e.g. 2026-12-15T00:00:00Z)")
    p.add_argument("--until", help="Only runs at or before this ISO time")
    p.add_argument("--output", help="Output Markdown path (default: reports/monitoring_report.md)")
    p.add_argument("--fail-on-breach", action="store_true", help="Exit 1 if any monitored threshold is breached")
    return p


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    try:
        settings: Settings = load_settings(args.config)
    except ConfigError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
    log_path = Path(args.logs) if args.logs else settings.logs_dir / "runs.jsonl"
    runs = read_runs(log_path.parent) if log_path.name == "runs.jsonl" else _read_file(log_path)
    selected = select(runs, source=args.source, since=args.since, until=args.until)
    summary = aggregate(selected, settings.monitoring.thresholds)

    md_path = Path(args.output) if args.output else settings.reports_dir / "monitoring_report.md"
    md_path.parent.mkdir(parents=True, exist_ok=True)
    generated_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    try:
        shown_log = log_path.resolve().relative_to(settings.root).as_posix()
    except ValueError:
        shown_log = log_path.as_posix()
    md_path.write_text(render_markdown(summary, generated_at=generated_at, source=args.source, log_path=shown_log),
                       encoding="utf-8", newline="\n")
    json_path = md_path.with_suffix(".json")
    json_path.write_text(json.dumps({"generated_at": generated_at, "source": args.source, "log": shown_log,
                                     "filters": {"since": args.since, "until": args.until}, **summary},
                                    indent=2, default=str) + "\n", encoding="utf-8", newline="\n")

    breaches = [a for a in summary["alerts"] if a["status"] == "breach"]
    print(f"{summary['total_runs']} runs | success {_pct(summary['success_rate'])} | blocked "
          f"{_pct(summary['blocked_rate'])} | failed {_pct(summary['failure_rate'])} | "
          f"p95 (LLM runs) {summary['latency_ms']['llm_runs']['p95']:,.0f} ms | total "
          f"{_usd(summary['cost']['total_usd'])} | breaches: {len(breaches)}", file=sys.stderr)
    print(f"Report: {md_path.as_posix()}\nData:   {json_path.as_posix()}", file=sys.stderr)
    return 1 if (args.fail_on_breach and breaches) else 0


def _read_file(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def cli() -> None:
    sys.exit(main())
