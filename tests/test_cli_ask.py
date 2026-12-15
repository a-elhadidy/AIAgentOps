"""End-to-end tests of `salesops-agent ask`, offline: a scripted model replaces the LLM.

They check the Step 3 contract: load config, load the versioned prompt,
initialize tools, invoke the agent, return the final answer, and write logs and
trace artifacts, for successful runs and for each kind of failure.
"""

from __future__ import annotations

import io
import json

import pytest

from salesops_agent import agent as agent_module
from salesops_agent.cli import main
from salesops_agent.schemas import RunRecord

from .conftest import FailingChatModel, answer, scripted, tool_call

SETUP_STAGES = ["config_loaded", "credentials_checked", "prompt_loaded", "data_loaded", "tools_initialized", "agent_built"]
ANSWER = "TechStart Inc renewal is at risk: the contract ended on 2026-05-28."


def use_model(monkeypatch, model):
    monkeypatch.setattr(agent_module, "init_chat_model", lambda *a, **kw: model)


def run_records(root):
    lines = (root / "logs" / "runs.jsonl").read_text(encoding="utf-8").splitlines()
    return [RunRecord.model_validate_json(line) for line in lines]  # also validates the schema


def trace_of(record):
    return json.loads(open(record.trace_path, encoding="utf-8").read())


def test_ask_runs_full_lifecycle_and_writes_artifacts(project_copy, monkeypatch, capsys):
    use_model(monkeypatch, scripted(
        tool_call("lookup_account_context", {"account_name_or_id": "TechStart Inc."}),
        answer(ANSWER),
    ))

    assert main(["ask", "Summarize the account risk for TechStart Inc.", "--task-id", "t-001"]) == 0
    assert capsys.readouterr().out.strip() == ANSWER

    [record] = run_records(project_copy)
    assert record.status == "success" and record.task_id == "t-001"
    assert record.tools_called == ["lookup_account_context"]
    assert (record.input_tokens, record.output_tokens) == (2000, 120)
    assert record.estimated_cost_usd == pytest.approx(2000 / 1e6 * 0.15 + 120 / 1e6 * 0.60)
    assert record.versions["prompt"] == "salesops_system@v1"

    trace = trace_of(record)
    events = trace["events"]
    assert [e["stage"] for e in events if e["type"] == "setup"] == SETUP_STAGES
    assert all(e["status"] == "ok" for e in events if e["type"] == "setup")
    assert [e["type"] for e in events if e["type"] != "setup"] == ["run_started", "tool_call", "tool_result", "llm_message"]
    tool_result = next(e for e in events if e["type"] == "tool_result")
    assert '"account_id": "A003"' in tool_result["output_preview"]  # the real tool ran against CRM data
    assert trace["final_output"] == ANSWER and trace["status"] == "success"
    assert (project_copy / "logs" / "app.jsonl").exists()


def test_missing_api_key_is_logged_and_traced(project_copy, monkeypatch, capsys):
    monkeypatch.delenv("OPENAI_API_KEY")
    assert main(["ask", "Summarize the current sales pipeline by stage."]) == 2

    [record] = run_records(project_copy)
    assert record.status == "failed" and "credentials_checked" in record.failure_reason
    trace = trace_of(record)
    assert trace["events"][-1]["type"] == "error" and trace["events"][-1]["stage"] == "credentials_checked"
    assert "OPENAI_API_KEY" in capsys.readouterr().err


def test_unknown_prompt_version_fails_at_prompt_stage(project_copy, monkeypatch, capsys):
    use_model(monkeypatch, scripted(answer("unused")))
    assert main(["ask", "hello", "--prompt-version", "v99"]) == 2

    [record] = run_records(project_copy)
    assert "prompt_loaded" in record.failure_reason and record.versions["prompt"] == "salesops_system@v99"
    stages = [(e["stage"], e["status"]) for e in trace_of(record)["events"] if e["type"] == "setup"]
    assert stages[-1] == ("prompt_loaded", "failed")


def test_llm_failure_during_run_is_logged(project_copy, monkeypatch):
    use_model(monkeypatch, FailingChatModel(messages=iter([])))
    assert main(["ask", "Summarize the current sales pipeline by stage."]) == 1

    [record] = run_records(project_copy)
    assert record.status == "failed" and "TimeoutError" in record.failure_reason
    assert trace_of(record)["error"] == record.failure_reason


def test_question_from_stdin_and_json_output(project_copy, monkeypatch, capsys):
    use_model(monkeypatch, scripted(tool_call("summarize_pipeline", {}), answer("Pipeline summary.")))
    monkeypatch.setattr("sys.stdin", io.StringIO("Summarize the current sales pipeline by stage.\n"))

    assert main(["ask", "-", "--json"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["answer"] == "Pipeline summary." and result["tool_calls"][0]["name"] == "summarize_pipeline"
    assert run_records(project_copy)[0].user_input == "Summarize the current sales pipeline by stage."


def test_empty_question_is_rejected(project_copy):
    assert main(["ask", "   "]) == 2
    assert not (project_copy / "logs" / "runs.jsonl").exists()
