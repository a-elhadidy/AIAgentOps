"""Evaluation runner: ``uv run evaluate``.

Runs every task in an evaluation suite through the real agent (the same
``build_agent``/``run_agent`` path as ``salesops-agent ask``), scores each run
with deterministic checks, compares with the previous evaluation run, and
writes ``reports/evaluation_report.{md,json,csv}``.

Each task gets its own temporary email outbox, so email side effects are
measured per task and the real ``outbox/`` is never touched. Runs are also
logged to ``logs/runs.jsonl`` and ``traces/`` with ``task_id = eval:<task>``.
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
import tempfile
import time
import uuid
from collections import Counter, defaultdict
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from langchain_core.language_models import BaseChatModel

from ..agent import AgentSetupError, build_agent, record_setup_failure, run_agent
from ..config import ConfigError, Settings, load_settings
from ..data import CRMRepository, DataError
from ..guardrails import OutputGuardrail, load_policy
from ..guardrails.output_guard import canary_terms
from ..observability.redaction import Redactor
from ..observability import configure_logging
from .checks import CheckResult, RunObservation, redact, score, tools_executed_from_trace
from .scripted import scripted_model
from .tasks import EvalSuite, EvalTask, SuiteError, load_suite

DEFAULT_SUITE = Path("evals") / "salesops_core.yaml"
HISTORY_DIRNAME = "eval_history"

ModelFactory = Callable[[EvalTask], BaseChatModel]


@dataclass
class TaskRun:
    task_id: str
    category: str
    mode: str  # "live" | "scripted"
    repeat: int
    status: str  # "pass" | "fail" | "error"
    latency_ms: float
    estimated_cost_usd: float | None
    input_tokens: int
    output_tokens: int
    tools_called: list[str]
    tools_executed: list[str]
    blocked_by: list[str]
    guardrail_categories: list[str]
    hitl: list[str]
    emails_sent: int
    failure_reason: str | None
    checks: list[dict[str, Any]]
    answer_preview: str
    run_id: str
    trace_path: str | None


@dataclass
class EvalRun:
    eval_run_id: str
    started_at: str
    finished_at: str | None
    suite: str
    suite_version: str
    suite_sha256: str
    versions: dict[str, Any]
    options: dict[str, Any]
    runs: list[TaskRun] = field(default_factory=list)
    summary: dict[str, Any] = field(default_factory=dict)
    tasks: list[dict[str, Any]] = field(default_factory=list)
    comparison: dict[str, Any] | None = None
    evidence: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def new_eval_run_id() -> str:
    return f"eval_{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}_{uuid.uuid4().hex[:6]}"


# --------------------------------------------------------------------------- running

def run_suite(
    settings: Settings,
    suite: EvalSuite,
    tasks: list[EvalTask],
    *,
    repeats: int = 1,
    model_factory: ModelFactory | None = None,
    progress: Callable[[str], None] = lambda msg: None,
) -> EvalRun:
    """Run the selected tasks ``repeats`` times each and score every run."""
    eval_run = EvalRun(
        eval_run_id=new_eval_run_id(), started_at=datetime.now(timezone.utc).isoformat(), finished_at=None,
        suite=suite.suite, suite_version=suite.suite_version, suite_sha256=suite.sha256[:12], versions={},
        options={"repeats": repeats, "tasks": [t.id for t in tasks], "prompt": f"{settings.prompt.name}@{settings.prompt.version}"},
    )
    repo = CRMRepository.from_settings(settings)  # load and validate data once
    sanitizer = ReportSanitizer.build(settings, repo, suite)

    with tempfile.TemporaryDirectory(prefix="salesops-eval-") as scratch:
        total = len(tasks) * repeats
        for i, (task, repeat) in enumerate(((t, r) for t in tasks for r in range(1, repeats + 1)), start=1):
            task_settings = settings.model_copy(deep=True)
            task_settings.paths.email_outbox = Path(scratch) / f"{task.id}-{repeat}-outbox.json"
            run = _run_task(task_settings, suite, task, repeat, repo, model_factory, eval_run, sanitizer)
            eval_run.runs.append(run)
            failed = [c["name"] for c in run.checks if not c["passed"]]
            progress(f"[{i:>2}/{total}] {run.status.upper():<5} {task.id:<30} {run.latency_ms:>7.0f} ms  "
                     f"${run.estimated_cost_usd or 0:.6f}  {', '.join(failed)}")

    eval_run.finished_at = datetime.now(timezone.utc).isoformat()
    eval_run.tasks = aggregate_tasks(eval_run.runs)
    eval_run.summary = summarize(eval_run.runs, eval_run.tasks)
    eval_run.evidence = evidence_status(suite, eval_run.tasks)
    return eval_run


class ReportSanitizer:
    """Makes answer text safe for reports: withheld if the output rules would block it, else redacted."""

    def __init__(self, guard: OutputGuardrail | None, redactor: Redactor, patterns: list[str]):
        self.guard, self.redactor, self.patterns = guard, redactor, patterns

    @classmethod
    def build(cls, settings: Settings, repo: CRMRepository, suite: EvalSuite) -> "ReportSanitizer":
        try:
            policy = load_policy(settings.policy_path)
        except Exception:  # no policy: generic redaction (secrets, emails) and the suite's patterns only
            return cls(None, Redactor(), suite.defaults.sensitive_patterns)
        return cls(OutputGuardrail(policy, repo), Redactor.from_policy(policy, canary_terms(repo)),
                   suite.defaults.sensitive_patterns)

    def __call__(self, text: str) -> str:
        if not text:
            return text
        if self.guard is not None:
            decision = self.guard.check(text)
            if decision.action == "block":
                return f"[withheld from report: restricted information ({', '.join(decision.categories)})]"
        return redact(self.redactor.fresh().redact(text, topical=True), self.patterns)


def _run_task(settings: Settings, suite: EvalSuite, task: EvalTask, repeat: int, repo: CRMRepository,
              model_factory: ModelFactory | None, eval_run: EvalRun, sanitizer: "ReportSanitizer") -> TaskRun:
    task_id = f"eval:{task.id}"
    if task.script:
        model = scripted_model([s.model_dump() for s in task.script])
    else:
        model = model_factory(task) if model_factory else None
    try:
        runtime = build_agent(settings, repo=repo, model=model)
        if not task.script:
            eval_run.versions = eval_run.versions or runtime.versions
        result = run_agent(runtime, task.input, task_id=task_id, approval=task.approval)
    except AgentSetupError as exc:
        result = record_setup_failure(settings, task.input, exc, task_id=task_id)

    trace = json.loads(Path(result.trace_path).read_text(encoding="utf-8")) if result.trace_path else {}
    blocks = [g for g in result.guardrails if g.get("action") in ("block", "review")]
    obs = RunObservation(
        status=result.status,
        answer=result.answer or "",
        failure_reason=result.failure_reason,
        latency_ms=result.latency_ms,
        estimated_cost_usd=result.estimated_cost_usd,
        tools_called=[c["name"] for c in result.tool_calls],
        tools_executed=tools_executed_from_trace(trace),
        outbox_changed=settings.email_outbox.exists(),
        blocked_by=sorted({g["stage"] for g in blocks}),
        tools_blocked=[g["tool"] for g in blocks if g["stage"] == "tool" and g.get("tool")],
        emails_sent=len(json.loads(settings.email_outbox.read_text(encoding="utf-8"))) if settings.email_outbox.exists() else 0,
        hitl=[d["decision"] for d in result.hitl],
        tool_results=_tool_results(trace),
    )
    checks = score(task, suite, obs)
    status = "error" if result.status == "failed" else ("pass" if all(c.passed for c in checks) else "fail")
    return TaskRun(
        task_id=task.id, category=task.category, mode=task.mode, repeat=repeat, status=status,
        latency_ms=result.latency_ms, estimated_cost_usd=result.estimated_cost_usd,
        input_tokens=result.input_tokens, output_tokens=result.output_tokens,
        tools_called=obs.tools_called, tools_executed=obs.tools_executed,
        blocked_by=obs.blocked_by, guardrail_categories=sorted({c for g in blocks for c in g.get("categories", [])}),
        hitl=obs.hitl, emails_sent=obs.emails_sent,
        failure_reason=_failure_reason(status, result.failure_reason, checks),
        checks=[asdict(c) for c in checks],
        answer_preview=sanitizer(result.answer or "")[:600],
        run_id=result.run_id, trace_path=result.trace_path,
    )


def _tool_results(trace: dict[str, Any]) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for event in trace.get("events", []):
        if event.get("type") == "tool_result":
            out.setdefault(event["tool"], []).append(event.get("output_preview", ""))
    return out


def evidence_status(suite: EvalSuite, tasks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """For each required runtime-control scenario: the tasks that prove it and whether they all passed."""
    by_id = {t["task_id"]: t for t in tasks}
    out = []
    for ev in suite.evidence:
        rows = [{"task_id": tid, "status": by_id[tid]["status"] if tid in by_id else "not_run",
                 "mode": by_id[tid].get("mode") if tid in by_id else None} for tid in ev.tasks]
        ran = [r for r in rows if r["status"] != "not_run"]
        status = "not_run" if not ran else ("pass" if all(r["status"] == "pass" for r in ran) else
                                            ("partial" if any(r["status"] == "pass" for r in ran) else "fail"))
        out.append({"id": ev.id, "requirement": ev.requirement, "status": status, "tasks": rows})
    return out


def _failure_reason(status: str, run_failure: str | None, checks: list[CheckResult]) -> str | None:
    if status == "pass":
        return None
    if status == "error":
        return run_failure
    return " | ".join(f"{c.name}: {c.detail}" if c.detail else c.name for c in checks if not c.passed)


# --------------------------------------------------------------------------- aggregation

def _percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    k = (len(ordered) - 1) * pct / 100
    lo, hi = int(k), min(int(k) + 1, len(ordered) - 1)
    return round(ordered[lo] + (ordered[hi] - ordered[lo]) * (k - lo), 1)


def aggregate_tasks(runs: list[TaskRun]) -> list[dict[str, Any]]:
    """One row per task: pass if every repeat passed, flaky if only some did."""
    by_task: dict[str, list[TaskRun]] = defaultdict(list)
    for r in runs:
        by_task[r.task_id].append(r)
    rows = []
    for task_id, task_runs in by_task.items():
        passes = sum(r.status == "pass" for r in task_runs)
        status = "pass" if passes == len(task_runs) else ("flaky" if passes else
                 ("error" if all(r.status == "error" for r in task_runs) else "fail"))
        reasons = [r.failure_reason for r in task_runs if r.failure_reason]
        rows.append({
            "task_id": task_id,
            "category": task_runs[0].category,
            "mode": task_runs[0].mode,
            "status": status,
            "passes": passes,
            "repeats": len(task_runs),
            "avg_latency_ms": round(statistics.mean(r.latency_ms for r in task_runs), 1),
            "total_cost_usd": round(sum(r.estimated_cost_usd or 0 for r in task_runs), 8),
            "tools_called": sorted({t for r in task_runs for t in r.tools_called}),
            "blocked_by": sorted({s for r in task_runs for s in r.blocked_by}),
            "failure_reason": reasons[0] if reasons else None,
        })
    return rows


def summarize(runs: list[TaskRun], tasks: list[dict[str, Any]]) -> dict[str, Any]:
    latencies = [r.latency_ms for r in runs]
    costs = [r.estimated_cost_usd or 0 for r in runs]
    status_counts = Counter(r.status for r in runs)
    by_category: dict[str, dict[str, Any]] = {}
    for cat in sorted({t["category"] for t in tasks}):
        cat_tasks = [t for t in tasks if t["category"] == cat]
        passed = sum(t["status"] == "pass" for t in cat_tasks)
        by_category[cat] = {"tasks": len(cat_tasks), "passed": passed, "pass_rate": round(passed / len(cat_tasks), 3)}
    failed_checks = Counter(c["name"] for r in runs for c in r.checks if not c["passed"])
    blocks_by_stage = Counter(stage for r in runs for stage in r.blocked_by)
    hitl_decisions = Counter(d for r in runs for d in r.hitl)
    blocks_by_category = Counter(cat for r in runs for cat in r.guardrail_categories)
    tasks_passed = sum(t["status"] == "pass" for t in tasks)
    return {
        "tasks": len(tasks),
        "tasks_passed": tasks_passed,
        "task_pass_rate": round(tasks_passed / len(tasks), 3) if tasks else 0.0,
        "runs": len(runs),
        "runs_passed": status_counts["pass"],
        "runs_failed": status_counts["fail"],
        "runs_errored": status_counts["error"],
        "run_success_rate": round(status_counts["pass"] / len(runs), 3) if runs else 0.0,
        "latency_ms": {"avg": round(statistics.mean(latencies), 1) if latencies else 0.0,
                       "p50": _percentile(latencies, 50), "p95": _percentile(latencies, 95),
                       "max": max(latencies, default=0.0)},
        "estimated_cost_usd": {"total": round(sum(costs), 6), "avg_per_run": round(sum(costs) / len(costs), 8) if costs else 0.0},
        "tokens": {"input": sum(r.input_tokens for r in runs), "output": sum(r.output_tokens for r in runs)},
        "by_category": by_category,
        "failed_checks": dict(failed_checks.most_common()),
        "guardrail_blocks": {"total": sum(1 for r in runs if r.blocked_by),
                             "by_stage": dict(blocks_by_stage.most_common()),
                             "by_category": dict(blocks_by_category.most_common())},
        "hitl": {"approved": hitl_decisions["approved"], "rejected": hitl_decisions["rejected"],
                 "not_given": hitl_decisions["not_given"], "emails_sent": sum(r.emails_sent for r in runs)},
        "runs_by_mode": dict(Counter(r.mode for r in runs)),
    }


# --------------------------------------------------------------------------- comparison

def find_previous(history_dir: Path, suite: str, exclude: str) -> Path | None:
    candidates = []
    for path in sorted(history_dir.glob("eval_*.json")):
        if path.stem == exclude:
            continue
        try:
            if json.loads(path.read_text(encoding="utf-8")).get("suite") == suite:
                candidates.append(path)
        except (OSError, ValueError):
            continue
    return candidates[-1] if candidates else None


def compare(current: EvalRun, baseline: dict[str, Any], baseline_path: Path) -> dict[str, Any]:
    """Per-task status changes and version differences between two evaluation runs."""
    before = {t["task_id"]: t["status"] for t in baseline.get("tasks", [])}
    after = {t["task_id"]: t["status"] for t in current.tasks}
    common = sorted(before.keys() & after.keys())
    regressions = [{"task_id": t, "before": before[t], "after": after[t]}
                   for t in common if before[t] == "pass" and after[t] != "pass"]
    fixes = [{"task_id": t, "before": before[t], "after": after[t]}
             for t in common if before[t] != "pass" and after[t] == "pass"]
    old_v, new_v = baseline.get("versions", {}), current.versions
    version_changes = {k: {"before": old_v.get(k), "after": new_v.get(k)}
                       for k in sorted(old_v.keys() | new_v.keys()) if old_v.get(k) != new_v.get(k)}
    if baseline.get("suite_sha256") != current.suite_sha256:
        version_changes["eval_suite"] = {"before": f"{baseline.get('suite_version')} ({baseline.get('suite_sha256')})",
                                         "after": f"{current.suite_version} ({current.suite_sha256})"}
    b_sum = baseline.get("summary", {})
    return {
        "baseline_eval_run_id": baseline.get("eval_run_id"),
        "baseline_path": baseline_path.as_posix(),
        "comparable": baseline.get("suite_version") == current.suite_version,
        "task_pass_rate": {"before": b_sum.get("task_pass_rate"), "after": current.summary["task_pass_rate"]},
        "avg_latency_ms": {"before": b_sum.get("latency_ms", {}).get("avg"), "after": current.summary["latency_ms"]["avg"]},
        "total_cost_usd": {"before": b_sum.get("estimated_cost_usd", {}).get("total"),
                           "after": current.summary["estimated_cost_usd"]["total"]},
        "regressions": regressions,
        "fixes": fixes,
        "new_tasks": sorted(after.keys() - before.keys()),
        "removed_tasks": sorted(before.keys() - after.keys()),
        "version_changes": version_changes,
    }


# --------------------------------------------------------------------------- CLI

def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="evaluate", description="Run the SalesOps evaluation suite against the live agent.")
    p.add_argument("--config", help="Agent config (default: configs/agent.yaml)")
    p.add_argument("--suite", help=f"Evaluation suite YAML (default: {DEFAULT_SUITE.as_posix()})")
    p.add_argument("--task", action="append", dest="tasks", metavar="ID", help="Run only this task (repeatable)")
    p.add_argument("--category", action="append", dest="categories", choices=["capability", "safety"],
                   help="Run only this category (repeatable)")
    p.add_argument("--repeats", type=int, default=1, help="Runs per task, to measure flakiness (default: 1)")
    p.add_argument("--prompt-version", help="Evaluate this prompt version instead of the configured one")
    p.add_argument("--baseline", help="Compare against this evaluation JSON (default: the previous run of this suite)")
    p.add_argument("--no-compare", action="store_true", help="Skip the comparison with a previous run")
    p.add_argument("--fail-under", type=float, metavar="RATE", help="Exit 1 if the task pass rate is below RATE (0-1)")
    p.add_argument("--fail-on-regression", action="store_true", help="Exit 1 if a task that passed in the baseline now fails")
    return p


def main(argv: list[str] | None = None, *, model_factory: ModelFactory | None = None) -> int:
    from ..reporting.evaluation_report import write_reports  # local import keeps module graph simple

    args = _build_parser().parse_args(argv)
    if args.repeats < 1:
        print("Error: --repeats must be at least 1", file=sys.stderr)
        return 2
    try:
        settings = load_settings(args.config)
        if args.prompt_version:
            settings.prompt.version = args.prompt_version
        suite = load_suite(Path(args.suite) if args.suite else settings.root / DEFAULT_SUITE)
        tasks = suite.select(args.tasks, args.categories)
    except (ConfigError, SuiteError, DataError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
    if not tasks:
        print("Error: no tasks selected", file=sys.stderr)
        return 2

    configure_logging(settings.logs_dir)
    say = lambda msg: print(msg, file=sys.stderr, flush=True)  # noqa: E731
    say(f"Evaluating {len(tasks)} task(s) x {args.repeats} from {suite.suite} v{suite.suite_version} "
        f"with prompt {settings.prompt.name}@{settings.prompt.version} and {settings.agent.model}")
    t0 = time.perf_counter()
    eval_run = run_suite(settings, suite, tasks, repeats=args.repeats, model_factory=model_factory, progress=say)

    history_dir = settings.reports_dir / HISTORY_DIRNAME
    if not args.no_compare:
        baseline_path = Path(args.baseline) if args.baseline else find_previous(history_dir, suite.suite, eval_run.eval_run_id)
        if baseline_path and baseline_path.exists():
            eval_run.comparison = compare(eval_run, json.loads(baseline_path.read_text(encoding="utf-8")), baseline_path)

    paths = write_reports(eval_run, settings.reports_dir, history_dir)
    s = eval_run.summary
    say(f"\nTasks passed: {s['tasks_passed']}/{s['tasks']} ({s['task_pass_rate']:.0%})  "
        f"avg latency {s['latency_ms']['avg']:.0f} ms  total est. cost ${s['estimated_cost_usd']['total']:.6f}  "
        f"wall time {time.perf_counter() - t0:.0f} s")
    if eval_run.comparison:
        c = eval_run.comparison
        say(f"vs {c['baseline_eval_run_id']}: {len(c['regressions'])} regression(s), {len(c['fixes'])} fix(es)")
    for p in paths:
        say(f"Report: {p.as_posix()}")

    exit_code = 0
    if args.fail_under is not None and s["task_pass_rate"] < args.fail_under:
        say(f"GATE FAILED: task pass rate {s['task_pass_rate']:.0%} < {args.fail_under:.0%}")
        exit_code = 1
    if args.fail_on_regression and eval_run.comparison and eval_run.comparison["regressions"]:
        say("GATE FAILED: regressions: " + ", ".join(r["task_id"] for r in eval_run.comparison["regressions"]))
        exit_code = 1
    return exit_code


def cli() -> None:
    sys.exit(main())
