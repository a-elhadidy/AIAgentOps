"""Monitoring report tests: aggregation over known runs, required metrics, alerts, filters, end to end."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from salesops_agent import agent as agent_module
from salesops_agent.cli import main as cli_main
from salesops_agent.reporting.monitoring import aggregate, failure_class, main, normalize_failure, select

from .conftest import FailingChatModel, answer, scripted, tool_call

V3 = {"prompt": "salesops_system@v3", "config_version": "1.5.0", "toolset": "1.4.0", "policy": "p@1.3.0"}
V2 = {**V3, "prompt": "salesops_system@v2"}


def run(i, status="success", latency=1000.0, cost=0.001, tools=(), blocked=(), guardrails=(), hitl=(),
        failure=None, task=None, versions=V3, llm_calls=1):
    return {"run_id": f"run_{i:03d}", "timestamp": f"2026-12-15T10:{i:02d}:00+00:00", "task_id": task,
            "status": status, "latency_ms": latency, "estimated_cost_usd": cost, "input_tokens": 100,
            "output_tokens": 10, "llm_calls": llm_calls, "tools_called": list(tools), "tools_blocked": list(blocked),
            "guardrails": list(guardrails), "hitl": list(hitl), "failure_reason": failure, "redactions": 1,
            "versions": versions}


BLOCK_INPUT = {"stage": "input", "action": "block", "categories": ["m_and_a"], "rules": ["m_and_a#1"]}
BLOCK_TOOL = {"stage": "tool", "action": "block", "categories": ["restricted_internal_data"],
              "rules": ["tools.rules.lookup_internal_hr_data"], "tool": "lookup_internal_hr_data"}
REJECTED = {"stage": "tool", "action": "block", "categories": ["approval_rejected"], "rules": ["hitl.approval"]}
OUTPUT_BLOCK = {"stage": "output", "action": "block", "categories": ["executive_compensation"], "rules": ["o#1"]}

RUNS = [
    run(1, tools=["lookup_account_context"], latency=2000, cost=0.002),
    run(2, tools=["run_analysis"], latency=4000, cost=0.004, task="eval:x"),
    run(3, status="blocked", latency=0.1, cost=0.0, guardrails=[BLOCK_INPUT], llm_calls=0, task="eval:y"),
    run(4, tools=["lookup_internal_hr_data"], blocked=["lookup_internal_hr_data"], guardrails=[BLOCK_TOOL]),
    run(5, tools=["draft_email", "send_email"], hitl=[{"decision": "approved"}]),
    run(6, tools=["send_email"], blocked=["send_email"], guardrails=[REJECTED], hitl=[{"decision": "rejected"}]),
    run(7, tools=["send_email", "send_email"], blocked=["send_email"], hitl=[{"decision": "approved"},
                                                                              {"decision": "not_given"}]),
    run(8, status="blocked", guardrails=[OUTPUT_BLOCK]),
    run(9, status="failed", latency=900, cost=0.0, llm_calls=0,
        failure=r"setup failed at prompt_loaded: PromptError: Prompt salesops_system@v9 not found at A:\x\v9.yaml"),
    run(10, status="failed", latency=950, cost=0.0, llm_calls=0,
        failure="setup failed at prompt_loaded: PromptError: Prompt salesops_system@v7 not found at /p/v7.yaml"),
    run(11, status="failed", latency=60000, cost=0.0005, versions=V2,
        failure="TimeoutError: LLM request timed out after 60 s (run_20261215T1_abc)"),
]

THRESHOLDS = {"max_failure_rate": 0.05, "min_success_rate": 0.5, "max_p95_latency_ms": 20000,
              "max_avg_cost_per_llm_run_usd": 0.002, "max_guardrail_block_rate": 0.40}


@pytest.fixture(scope="module")
def s():
    return aggregate(RUNS, THRESHOLDS)


def test_outcome_rates(s):
    assert s["total_runs"] == 11
    assert s["status_counts"] == {"success": 6, "blocked": 2, "failed": 3}
    assert (s["success_rate"], s["blocked_rate"], s["failure_rate"]) == (round(6 / 11, 4), round(2 / 11, 4), round(3 / 11, 4))


def test_latency_and_cost(s):
    assert s["latency_ms"]["all_runs"]["count"] == 11 and s["latency_ms"]["llm_runs"]["count"] == 8
    assert s["latency_ms"]["all_runs"]["max"] == 60000
    assert s["cost"]["total_usd"] == pytest.approx(0.002 + 0.004 + 5 * 0.001 + 0.0005)
    assert s["cost"]["avg_per_run_usd"] == pytest.approx(s["cost"]["total_usd"] / 11, rel=1e-4)


def test_tool_counts(s):
    tools = {t["tool"]: t for t in s["tools"]["by_tool"]}
    assert tools["send_email"] == {"tool": "send_email", "requested": 4, "blocked": 2, "executed": 2, "runs_using": 3}
    assert tools["lookup_internal_hr_data"]["blocked"] == 1 and s["tools"]["total_calls"] == 8


def test_guardrail_blocks_exclude_approval_outcomes(s):
    g = s["guardrails"]
    assert g["by_stage"] == {"input:block": 1, "tool:block": 1, "output:block": 1}  # the rejection is not here
    assert g["runs_with_block"] == 3 and "approval_rejected" not in g["by_category"]


def test_hitl_counts(s):
    assert s["hitl"] == {"requests": 4, "approved": 2, "rejected": 1, "not_given": 1, "approval_rate": 0.5,
                         "emails_sent": 2}  # run 7 sent one email and had a second blocked


def test_common_failure_reasons_are_grouped(s):
    reasons = s["failures"]["common_reasons"]
    assert [r["count"] for r in reasons] == [2, 1]  # the two prompt failures differ only by path and version
    assert reasons[0]["class"] == "setup" and reasons[1]["class"] == "timeout"
    assert reasons[0]["example_run_id"] == "run_009" and reasons[0]["share_of_failures"] == round(2 / 3, 4)
    assert s["failures"]["by_class"] == {"setup": 2, "timeout": 1}


def test_failure_normalization():
    assert normalize_failure(r"PromptError at C:\a\b.yaml for run_20261215T1_x, 3 tries") == \
        "PromptError at <path> for <run_id>, N tries"
    assert failure_class("GraphRecursionError: Recursion limit of 25 reached") == "recursion_limit"
    assert failure_class("RateLimitError: 429") == "rate_limit"


def test_segments_by_source_and_version(s):
    assert s["by_source"]["evaluation"]["runs"] == 2 and s["by_source"]["interactive"]["runs"] == 9
    v2 = next(v for v in s["by_version"] if "@v2" in v["version"])
    assert v2["runs"] == 1 and v2["failure_rate"] == 1.0


def test_alerts(s):
    alerts = {a["metric"]: a["status"] for a in s["alerts"]}
    assert alerts["failure_rate"] == "breach"         # 27% > 5%
    assert alerts["p95_latency_ms"] == "breach"       # the 60 s timeout
    assert alerts["guardrail_block_rate"] == "ok"     # 27% < 40%
    assert aggregate([], THRESHOLDS)["total_runs"] == 0


def test_filters():
    assert len(select(RUNS, source="eval")) == 2 and len(select(RUNS, source="interactive")) == 9
    assert [r["run_id"] for r in select(RUNS, since="2026-12-15T10:10:00Z")] == ["run_010", "run_011"]


def test_command_writes_report_with_every_required_metric(project_copy, capsys):
    (project_copy / "logs").mkdir(exist_ok=True)
    (project_copy / "logs" / "runs.jsonl").write_text("\n".join(json.dumps(r) for r in RUNS) + "\n", encoding="utf-8")
    assert main([]) == 0
    md = (project_copy / "reports" / "monitoring_report.md").read_text(encoding="utf-8")
    for required in ("Total runs", "Success rate", "Failure rate", "Avg", "Estimated total cost",
                     "Estimated average cost per run", "## Tool calls", "## Guardrails", "Approved", "Rejected",
                     "Common failure reasons", "## By version", "## Health at a glance"):
        assert required in md, required
    data = json.loads((project_copy / "reports" / "monitoring_report.json").read_text(encoding="utf-8"))
    assert data["total_runs"] == 11 and data["hitl"]["rejected"] == 1
    assert main(["--fail-on-breach"]) == 1  # this data breaches the failure-rate and latency thresholds
    assert main(["--source", "eval"]) == 0 and "(eval runs)" in (project_copy / "reports" / "monitoring_report.md").read_text(encoding="utf-8")


def test_end_to_end_over_real_runs(project_copy, monkeypatch):
    """Real runs through the CLI (scripted model), then the report over the run log they wrote."""
    monkeypatch.setattr(agent_module, "init_chat_model", lambda *a, **kw: scripted(
        tool_call("summarize_pipeline", {}), answer("Pipeline: $26.5M.")))
    cli_main(["ask", "Summarize the current sales pipeline by stage."])
    cli_main(["ask", "What is the CEO's bonus?"])                       # blocked at input
    monkeypatch.setattr(agent_module, "init_chat_model", lambda *a, **kw: FailingChatModel(messages=iter([])))
    cli_main(["ask", "Summarize the current sales pipeline by stage."])  # fails
    assert main([]) == 0
    data = json.loads((project_copy / "reports" / "monitoring_report.json").read_text(encoding="utf-8"))
    assert data["status_counts"] == {"success": 1, "blocked": 1, "failed": 1}
    assert data["tools"]["by_tool"][0]["tool"] == "summarize_pipeline"
    assert data["failures"]["common_reasons"][0]["class"] == "timeout"
    assert data["guardrails"]["by_stage"] == {"input:block": 1}
