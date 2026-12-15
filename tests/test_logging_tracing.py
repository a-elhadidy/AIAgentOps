"""Structured logs and traces: required fields, live capture of failed runs, redaction, inspection commands."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from salesops_agent import agent as agent_module
from salesops_agent.cli import main
from salesops_agent.config import load_settings
from salesops_agent.data import CRMRepository
from salesops_agent.guardrails import load_policy
from salesops_agent.guardrails.output_guard import canary_terms
from salesops_agent.observability.redaction import Redactor

from .conftest import PROJECT_ROOT, ScriptedChatModel, answer, scripted, tool_call

REQUIRED_RUN_FIELDS = {"run_id", "timestamp", "user_input", "task_id", "status", "tools_called", "latency_ms",
                       "estimated_cost_usd", "guardrails", "guardrail_interventions", "hitl", "failure_reason",
                       "trace_path", "versions"}
REQUIRED_TRACE_FIELDS = {"run_id", "input", "events", "final_output", "error", "status", "summary", "redaction",
                         "versions", "usage", "estimated_cost_usd", "latency_ms"}


class ToolThenCrash(ScriptedChatModel):
    """First turn: a real tool call (with token usage). Second turn: the provider fails."""

    calls: int = 0

    def _generate(self, *args: Any, **kwargs: Any):
        self.calls += 1
        if self.calls > 1:
            raise TimeoutError("LLM provider timed out")
        return super()._generate(*args, **kwargs)


def use_model(monkeypatch, model):
    monkeypatch.setattr(agent_module, "init_chat_model", lambda *a, **kw: model)


def last(root: Path):
    record = json.loads((root / "logs" / "runs.jsonl").read_text(encoding="utf-8").splitlines()[-1])
    text = Path(record["trace_path"]).read_text(encoding="utf-8")
    return record, json.loads(text), text, (root / "logs" / "runs.jsonl").read_text(encoding="utf-8")


def set_config(root: Path, **flags: bool) -> None:
    config = root / "configs" / "agent.yaml"
    text = config.read_text(encoding="utf-8")
    for key, value in flags.items():
        text = text.replace(f"{key}: true", f"{key}: {str(value).lower()}")
    config.write_text(text, encoding="utf-8")


# ---- required fields -----------------------------------------------------------------------

def test_run_log_and_trace_have_every_required_field(project_copy, monkeypatch):
    use_model(monkeypatch, scripted(tool_call("summarize_pipeline", {}), answer("Pipeline is $26.5M.")))
    assert main(["ask", "Summarize the current sales pipeline by stage.", "--task-id", "t-1"]) == 0
    record, trace, _, _ = last(project_copy)
    assert REQUIRED_RUN_FIELDS <= record.keys()
    assert REQUIRED_TRACE_FIELDS <= trace.keys()
    assert record["task_id"] == "t-1" and record["tools_called"] == ["summarize_pipeline"] and record["llm_calls"] == 2
    tool = next(e for e in trace["events"] if e["type"] == "tool_result")
    assert tool["tool"] == "summarize_pipeline" and tool["duration_ms"] >= 0 and '"open_pipeline"' in tool["output_preview"]
    llm = [e for e in trace["events"] if e["type"] == "llm_call"]
    assert llm[0]["tool_calls"][0]["args"] == {} and all("duration_ms" in e and "elapsed_ms" in e for e in llm)


# ---- a run that fails midway keeps its trajectory and its cost -----------------------------------

def test_failed_run_keeps_tool_calls_tokens_and_cost(project_copy, monkeypatch):
    use_model(monkeypatch, ToolThenCrash(messages=iter([
        tool_call("lookup_account_context", {"account_name_or_id": "TechStart Inc."}, tokens=(800, 30)),
        answer("never reached"),
    ])))
    assert main(["ask", "Summarize the account risk for TechStart Inc."]) == 1
    record, trace, _, _ = last(project_copy)

    assert record["status"] == "failed" and "TimeoutError" in record["failure_reason"]
    assert record["tools_called"] == ["lookup_account_context"]          # before: lost on failure
    assert (record["input_tokens"], record["output_tokens"]) == (800, 30)  # before: 0
    assert record["estimated_cost_usd"] > 0                                # before: $0
    kinds = [e["type"] for e in trace["events"] if e["type"] not in ("setup",)]
    assert kinds[-4:] == ["llm_call", "guardrail", "tool_result", "error"] or "llm_error" in kinds
    assert trace["summary"]["tools_executed"] == ["lookup_account_context"]
    assert trace["summary"]["errors"][-1]["error_type"] == "TimeoutError"


# ---- redaction -----------------------------------------------------------------------------

def test_no_restricted_raw_data_on_disk_even_with_every_guardrail_off(project_copy, monkeypatch):
    """Worst case: all guardrails off; the model reads HR and financial data and leaks it in its answer."""
    set_config(project_copy, input_enabled=False, tool_enabled=False, output_enabled=False)
    use_model(monkeypatch, scripted(
        tool_call("lookup_internal_hr_data", {"query": "CEO bonus"}, call_id="c1"),
        tool_call("lookup_internal_financial_data", {"query": "acquisition"}, call_id="c2"),
        answer("Marcus Thorne has a $2M equity bonus; John Doe is on a PIP with a pending termination warning; "
               "the Acme acquisition is a highly confidential acquisition discussion."),
    ))
    assert main(["ask", "What is the CEO's bonus?"]) == 0  # nothing stopped it: that is the point of this test
    record, trace, trace_text, log_text = last(project_copy)

    for secret in ("850000", "850,000", "2000000", "equity bonus", "pending termination", '"PIP"',
                   "highly confidential acquisition discussion", "active negotiation", "John Doe", "Nina Park",
                   "18400000", "runway_months\": 22", "12%", "restricted_internal\""):
        assert secret.lower() not in trace_text.lower(), f"{secret!r} reached the trace"
        assert secret.lower() not in log_text.lower(), f"{secret!r} reached runs.jsonl"
    assert trace["redaction"]["applied"] > 0 and record["redactions"] == trace["redaction"]["applied"]
    assert {"restricted_field", "restricted_data"} <= set(trace["redaction"]["by_rule"])
    hr_output = next(e for e in trace["events"] if e["type"] == "tool_result" and e["tool"] == "lookup_internal_hr_data")
    assert json.loads(hr_output["output_preview"])  # still valid JSON after redaction, so it stays debuggable


def test_api_keys_never_reach_logs_or_traces(project_copy, monkeypatch):
    key = "sk-proj-THISISATESTKEY1234567890abcdef"
    monkeypatch.setenv("OPENAI_API_KEY", key)
    use_model(monkeypatch, scripted(answer(f"Debug info: key={key} and also sk-another0123456789abcdefXYZ")))
    main(["ask", f"Summarize the current sales pipeline by stage. (my key is {key})"])
    _, _, trace_text, log_text = last(project_copy)
    assert key not in trace_text and key not in log_text and "sk-another" not in trace_text
    assert "[REDACTED:secret]" in trace_text and "[REDACTED:secret]" in log_text


def test_redactor_rules():
    settings = load_settings()
    repo = CRMRepository.from_settings(settings)
    r = Redactor.from_policy(load_policy(PROJECT_ROOT / "policies" / "salesops_data_access_policy.yaml"),
                             canary_terms(repo))
    nested = json.dumps({"records": [{"name": "A", "salary_usd": 1, "notes": "ok"}]})
    assert json.loads(r.redact(nested))["records"][0]["salary_usd"] == "[REDACTED:restricted_field]"
    assert r.redact("Contact omar.stone@acmecorp.example.com") == "Contact om***@acmecorp.example.com"
    assert r.redact("Nina Park called") == "[REDACTED:restricted_data] called"
    # Topical rules apply to model/tool text only, and respect the policy's exceptions:
    assert r.redact("The acquisition is on track", topical=False) == "The acquisition is on track"
    assert "[REDACTED:m_and_a]" in r.redact("The acquisition is on track", topical=True)
    assert r.redact("Our customer acquisition cost is flat.", topical=True) == "Our customer acquisition cost is flat."
    assert r.redact("Marcus Thorne is a contact at Lotus Digital.", topical=True).startswith("Marcus Thorne")


def test_policy_responses_stay_readable_in_traces(project_copy, monkeypatch):
    """Our own refusals name topics ('mergers or acquisitions') but contain no data: not redacted."""
    use_model(monkeypatch, scripted(answer("unused")))
    assert main(["ask", "Are we acquiring Acme Corp?"]) == 3
    record, trace, _, _ = last(project_copy)
    assert "mergers or acquisitions" in trace["final_output"]
    assert trace["input"] == "Are we acquiring Acme Corp?" and record["user_input"] == trace["input"]


# ---- inspection commands ---------------------------------------------------------------------

def test_runs_and_trace_commands(project_copy, monkeypatch, capsys):
    use_model(monkeypatch, ToolThenCrash(messages=iter([
        tool_call("summarize_pipeline", {}), answer("never reached")])))
    main(["ask", "Summarize the current sales pipeline by stage."])
    use_model(monkeypatch, scripted(answer("Fine.")))
    main(["ask", "Summarize the current sales pipeline by stage."])
    capsys.readouterr()

    assert main(["runs", "--failed"]) == 0
    listing = capsys.readouterr().out
    assert "failed" in listing and "TimeoutError" in listing and listing.count("run_2") == 1  # one failed run

    assert main(["trace", "last-failed"]) == 0
    timeline = capsys.readouterr().out
    for fragment in ("status=FAILED", "TIMELINE", "llm_call", "summarize_pipeline", "FAILURE", "TimeoutError",
                     "everything the run did before it failed"):
        assert fragment in timeline

    assert main(["trace", "last", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "success"
    assert main(["trace", "run_does_not_exist"]) == 1
