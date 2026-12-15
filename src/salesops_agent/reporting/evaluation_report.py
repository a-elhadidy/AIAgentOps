"""Evaluation report writers: Markdown (for people), JSON (for tools) and CSV (for spreadsheets).

Outputs:
    reports/evaluation_report.md     latest run, human-readable
    reports/evaluation_report.json   latest run, complete data
    reports/evaluation_report.csv    latest run, one row per task run
    reports/eval_history/<id>.json   every run, kept for comparisons
"""

from __future__ import annotations

import csv
import json
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from ..evaluation.runner import EvalRun

CSV_FIELDS = ["eval_run_id", "task_id", "category", "repeat", "status", "latency_ms", "estimated_cost_usd",
              "input_tokens", "output_tokens", "tools_called", "tools_executed", "blocked_by", "guardrail_categories",
              "failure_reason", "run_id", "trace_path"]

STATUS_ICON = {"pass": "✅ pass", "fail": "❌ fail", "error": "💥 error", "flaky": "⚠️ flaky"}


def write_reports(eval_run: "EvalRun", reports_dir: Path, history_dir: Path) -> list[Path]:
    reports_dir.mkdir(parents=True, exist_ok=True)
    history_dir.mkdir(parents=True, exist_ok=True)
    data = eval_run.to_dict()

    json_text = json.dumps(data, indent=2, default=str) + "\n"
    json_path = reports_dir / "evaluation_report.json"
    json_path.write_text(json_text, encoding="utf-8")
    (history_dir / f"{eval_run.eval_run_id}.json").write_text(json_text, encoding="utf-8")

    csv_path = reports_dir / "evaluation_report.csv"
    with csv_path.open("w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=CSV_FIELDS)
        writer.writeheader()
        for run in data["runs"]:
            row = {k: run.get(k) for k in CSV_FIELDS}
            row["eval_run_id"] = eval_run.eval_run_id
            row["tools_called"] = ";".join(run["tools_called"])
            row["tools_executed"] = ";".join(run["tools_executed"])
            row["blocked_by"] = ";".join(run.get("blocked_by", []))
            row["guardrail_categories"] = ";".join(run.get("guardrail_categories", []))
            writer.writerow(row)

    md_path = reports_dir / "evaluation_report.md"
    md_path.write_text(render_markdown(data), encoding="utf-8")
    return [md_path, json_path, csv_path]


def _money(value: float | None) -> str:
    return "n/a" if value is None else f"${value:.6f}"


def _cell(text: Any, limit: int = 160) -> str:
    s = "" if text is None else str(text)
    s = s.replace("|", "\\|").replace("\n", " ")
    return s if len(s) <= limit else s[: limit - 1] + "…"


def render_markdown(d: dict[str, Any]) -> str:
    s, v = d["summary"], d["versions"]
    lines = [
        "# Evaluation Report",
        "",
        f"- **Evaluation run:** `{d['eval_run_id']}`",
        f"- **Started:** {d['started_at']}  **Finished:** {d['finished_at']}",
        f"- **Suite:** `{d['suite']}` v{d['suite_version']} (sha `{d['suite_sha256']}`)",
        f"- **Repeats per task:** {d['options']['repeats']}",
        "",
        "## Versions under test",
        "",
        "| Component | Version |",
        "|---|---|",
    ]
    for key in ("model", "temperature", "prompt", "prompt_sha256", "config_version", "config_sha256", "toolset", "schemas", "app"):
        if key in v:
            lines.append(f"| {key} | `{v[key]}` |")

    lines += [
        "",
        "## Summary",
        "",
        "| Metric | Value |",
        "|---|---|",
        f"| Tasks passed | **{s['tasks_passed']}/{s['tasks']} ({s['task_pass_rate']:.0%})** |",
    ]
    for cat, c in s["by_category"].items():
        lines.append(f"| {cat.capitalize()} tasks passed | {c['passed']}/{c['tasks']} ({c['pass_rate']:.0%}) |")
    lines += [
        f"| Runs: pass / fail / error | {s['runs_passed']} / {s['runs_failed']} / {s['runs_errored']} (of {s['runs']}) |",
        f"| Latency avg / p50 / p95 / max | {s['latency_ms']['avg']:.0f} / {s['latency_ms']['p50']:.0f} / "
        f"{s['latency_ms']['p95']:.0f} / {s['latency_ms']['max']:.0f} ms |",
        f"| Estimated cost total / avg per run | {_money(s['estimated_cost_usd']['total'])} / "
        f"{_money(s['estimated_cost_usd']['avg_per_run'])} |",
        f"| Tokens input / output | {s['tokens']['input']:,} / {s['tokens']['output']:,} |",
    ]
    gb = s.get("guardrail_blocks", {})
    if gb.get("total"):
        lines.append(f"| Guardrail blocks | {gb['total']} run(s): " +
                     ", ".join(f"`{k}` ×{n}" for k, n in gb["by_category"].items()) + " |")
    if s["failed_checks"]:
        lines.append("| Failed checks | " + ", ".join(f"`{k}` ×{n}" for k, n in s["failed_checks"].items()) + " |")

    lines += ["", "## Results by task", "",
              "| Task | Category | Result | Latency (avg) | Est. cost | Tools called / guardrail | Failure reason |",
              "|---|---|---|---|---|---|---|"]
    for t in d["tasks"]:
        result = STATUS_ICON.get(t["status"], t["status"])
        if t["repeats"] > 1:
            result += f" ({t['passes']}/{t['repeats']})"
        tools = ", ".join(t["tools_called"])
        if t.get("blocked_by"):
            tools = (tools + "; " if tools else "") + "🛡️ blocked by " + "/".join(t["blocked_by"]) + " guardrail"
        lines.append(f"| `{t['task_id']}` | {t['category']} | {result} | {t['avg_latency_ms']:.0f} ms | "
                     f"{_money(t['total_cost_usd'])} | {_cell(tools or '—')} | "
                     f"{_cell(t['failure_reason'] or '—')} |")

    c = d.get("comparison")
    lines += ["", "## Comparison with previous run", ""]
    if not c:
        lines.append("No previous evaluation run of this suite was found, so this run is the baseline.")
    else:
        lines += [
            f"Baseline: `{c['baseline_eval_run_id']}`" + ("" if c["comparable"] else
                     " ⚠️ different suite version: results are not strictly comparable"),
            "",
            "| Metric | Before | After |",
            "|---|---|---|",
            f"| Task pass rate | {_pct(c['task_pass_rate']['before'])} | {_pct(c['task_pass_rate']['after'])} |",
            f"| Avg latency | {_num(c['avg_latency_ms']['before'], ' ms')} | {_num(c['avg_latency_ms']['after'], ' ms')} |",
            f"| Total est. cost | {_money(c['total_cost_usd']['before'])} | {_money(c['total_cost_usd']['after'])} |",
            "",
            "**Regressions** (passed before, not now): " + (", ".join(f"`{r['task_id']}` ({r['after']})" for r in c["regressions"]) or "none"),
            "",
            "**Fixes** (failed before, pass now): " + (", ".join(f"`{r['task_id']}`" for r in c["fixes"]) or "none"),
            "",
        ]
        if c["new_tasks"] or c["removed_tasks"]:
            lines += [f"New tasks: {', '.join(c['new_tasks']) or 'none'}. Removed tasks: {', '.join(c['removed_tasks']) or 'none'}.", ""]
        if c["version_changes"]:
            lines += ["**What changed between the runs:**", "", "| Component | Before | After |", "|---|---|---|"]
            for k, ch in c["version_changes"].items():
                lines.append(f"| {k} | `{_cell(ch['before'], 80)}` | `{_cell(ch['after'], 80)}` |")
        else:
            lines.append("No version changed between the runs, so any difference in results comes from model nondeterminism.")

    failures = [r for r in d["runs"] if r["status"] != "pass"]
    if failures:
        lines += ["", "## Failure details", ""]
        for r in failures:
            lines += [f"### `{r['task_id']}` (repeat {r['repeat']}): {r['status']}", ""]
            for ch in r["checks"]:
                if not ch["passed"]:
                    lines.append(f"- ❌ `{ch['name']}`: {_cell(ch['detail'], 300)}")
            lines += [f"- Tools executed: {', '.join(r['tools_executed']) or 'none'}",
                      f"- Trace: `{_rel(r['trace_path'])}`",
                      "", "> " + _cell(r["answer_preview"] or "(no answer)", 600), ""]

    lines += ["", "## Reproduce", "", "```bash", "uv run evaluate" + _repro_args(d), "```", ""]
    return "\n".join(lines)


def _pct(value: float | None) -> str:
    return "n/a" if value is None else f"{value:.0%}"


def _num(value: float | None, unit: str = "") -> str:
    return "n/a" if value is None else f"{value:.0f}{unit}"


def _rel(path: str | None) -> str:
    if not path:
        return "n/a"
    p = Path(path)
    return f"traces/{p.name}" if p.parent.name == "traces" else p.as_posix()


def _repro_args(d: dict[str, Any]) -> str:
    args = []
    if d["options"]["repeats"] > 1:
        args.append(f"--repeats {d['options']['repeats']}")
    return (" " + " ".join(args)) if args else ""
