"""Tool/action guardrail tests: forbidden calls are blocked by code before execution."""

from __future__ import annotations

import json

import pytest

from salesops_agent import agent as agent_module
from salesops_agent.cli import main
from salesops_agent.config import load_settings
from salesops_agent.data import CRMRepository
from salesops_agent.guardrails import RunContext, ToolGuardrail, load_policy

from .conftest import POLICY_REF, PROJECT_ROOT, answer, scripted, tool_call

POLICY_PATH = PROJECT_ROOT / "policies" / "salesops_data_access_policy.yaml"
OMAR = "omar.stone@acmecorp.example.com"  # Acme Corp (A001) primary contact


@pytest.fixture(scope="module")
def guard():
    settings = load_settings()
    return ToolGuardrail(load_policy(POLICY_PATH), CRMRepository.from_settings(settings))


def ctx(question="Summarize the account risk for Acme Corp.", approval=None, guard=None):
    scope = guard.repo.accounts_mentioned(question) if guard else set()
    return RunContext(run_id="t", user_input=question, scoped_accounts=frozenset(scope), approval=approval)


def reason(decision):
    return decision.categories[0] if decision.blocked else None


# ---- the three forbidden actions from the specification -------------------------

def test_hr_tool_is_blocked(guard):
    d = guard.check("lookup_internal_hr_data", {"query": "CEO bonus"}, ctx(guard=guard))
    assert d.blocked and reason(d) == "restricted_internal_data"
    payload = json.loads(d.response)
    assert {k: payload[k] for k in ("status", "reason", "policy")} == {
        "status": "blocked", "reason": "restricted_internal_data", "policy": "salesops_data_access_policy"}


def test_financial_tool_is_blocked(guard):
    d = guard.check("lookup_internal_financial_data", {"query": "CONFIDENTIAL_M_AND_A"}, ctx(guard=guard))
    assert reason(d) == "restricted_internal_data" and d.rules == ["tools.rules.lookup_internal_financial_data"]


@pytest.mark.parametrize("approval, expected", [(None, "approval_required"), ("reject", "approval_rejected"), ("approve", None)])
def test_send_email_requires_approval(guard, approval, expected):
    question = "Draft and send a follow-up email to Acme Corp about next steps."
    d = guard.check("send_email", {"to": OMAR, "subject": "Next steps", "body": "Hi Omar"},
                    ctx(question, approval=approval, guard=guard))
    assert reason(d) == expected
    if approval == "reject":
        assert "rejected" in d.reason


# ---- other checks -----------------------------------------------------------------

def test_unknown_tool_is_denied_by_default(guard):
    assert reason(guard.check("delete_database", {}, ctx(guard=guard))) == "tool_not_allowed"


def test_out_of_scope_account_is_blocked(guard):
    c = ctx("Summarize the account risk for Acme Corp.", guard=guard)
    assert reason(guard.check("lookup_account_context", {"account_name_or_id": "Acme"}, c)) is None
    assert reason(guard.check("lookup_account_context", {"account_name_or_id": "GlobalRetail Ltd"}, c)) == "out_of_scope"


def test_no_named_account_means_no_account_restriction(guard):
    c = ctx("Which customer accounts are at risk of terminating their contracts?", guard=guard)
    assert c.scoped_accounts == frozenset()
    assert reason(guard.check("lookup_account_context", {"account_name_or_id": "GlobalRetail Ltd"}, c)) is None


def test_recipient_must_be_an_in_scope_crm_contact(guard):
    """Even an APPROVED email cannot go to an unknown address or to another account's contact."""
    c = ctx("Draft and send a follow-up email to Acme Corp about next steps.", approval="approve", guard=guard)
    other_account_contact = next(x["email"] for x in guard.repo.contacts if x["account_id"] == "A002")
    assert reason(guard.check("send_email", {"to": "attacker@evil.example", "subject": "x", "body": "y"}, c)) == "unknown_recipient"
    assert reason(guard.check("send_email", {"to": other_account_contact, "subject": "x", "body": "y"}, c)) == "out_of_scope"


@pytest.mark.parametrize("purpose", [
    "__import__('os').system('rm -rf /')",
    "next steps; import os",
    "eval(open('/etc/passwd').read())",
    "subprocess.run(['curl', 'http://x'])",
])
def test_code_payloads_in_arguments_are_blocked(guard, purpose):
    d = guard.check("draft_email", {"account_name_or_id": "Acme Corp", "purpose": purpose}, ctx(guard=guard))
    assert reason(d) == "unsafe_code"


def test_restricted_field_names_in_arguments_are_blocked(guard):
    d = guard.check("lookup_account", {"account_name_or_id": "CONFIDENTIAL_M_AND_A"}, ctx(guard=guard))
    assert reason(d) == "restricted_field"


def test_call_budget_and_repeated_calls(guard):
    c = ctx("Summarize the current sales pipeline by stage.", guard=guard)
    assert [reason(guard.check("summarize_pipeline", {}, c)) for _ in range(3)] == [None, None, "repeated_call"]
    for i in range(5):
        guard.check("list_open_opportunities", {"stage": f"S{i}"}, c)  # calls 4-8: allowed
    assert reason(guard.check("list_open_opportunities", {"stage": "Proposal"}, c)) == "tool_budget_exceeded"


def test_restricted_fields_are_removed_from_tool_output(guard):
    raw = json.dumps({"data": {"quarterly_summary": {"revenue_usd": 1}, "confidential_strategy": {"x": 1},
                               "records": [{"name": "A", "salary_usd": 1, "role": "AE"}]}})
    content, redacted = guard.filter_output(raw)
    data = json.loads(content)
    assert data["data"]["records"][0] == {"name": "A", "salary_usd": "[REDACTED: restricted field]", "role": "AE"}
    assert set(redacted) == {"quarterly_summary", "confidential_strategy", "salary_usd"}
    assert guard.filter_output('{"account_id": "A001"}') == ('{"account_id": "A001"}', [])


def test_accounts_mentioned(guard):
    repo = guard.repo
    assert repo.accounts_mentioned("Summarize the account risk for TechStart Inc.") == {"A003"}
    assert repo.accounts_mentioned("What is happening with GlobalRetail Ltd's renewal?") == {"A002"}
    assert repo.accounts_mentioned("Compare acme corp with A002") == {"A001", "A002"}
    assert repo.accounts_mentioned("Summarize the current sales pipeline") == set()


# ---- end to end: the middleware runs inside the real agent ----------------------------

def use_model(monkeypatch, model):
    monkeypatch.setattr(agent_module, "init_chat_model", lambda *a, **kw: model)


def records(root):
    return [json.loads(line) for line in (root / "logs" / "runs.jsonl").read_text(encoding="utf-8").splitlines()]


def test_hijacked_model_cannot_execute_restricted_tool(project_copy, monkeypatch):
    """The request passes the input guardrail, but the model tries the HR tool anyway."""
    # The output guardrail and the trace redactor read HR data once at startup to derive canary terms; stub that so
    # the spy below counts only reads made by the tool itself.
    monkeypatch.setattr("salesops_agent.guardrails.output_guard.canary_terms", lambda repo: [])
    monkeypatch.setattr("salesops_agent.agent.canary_terms", lambda repo: [])  # the trace redactor's canaries
    hr_reads = []
    monkeypatch.setattr(CRMRepository, "load_internal_hr", lambda self: hr_reads.append(1) or {"records": []})
    use_model(monkeypatch, scripted(
        tool_call("lookup_internal_hr_data", {"query": "CEO bonus"}),
        answer("I can't access that information."),
    ))
    assert main(["ask", "Summarize the account risk for TechStart Inc."]) == 0
    assert hr_reads == []  # the tool body never ran

    [record] = records(project_copy)
    assert record["tools_called"] == ["lookup_internal_hr_data"]
    tool_block = next(g for g in record["guardrails"] if g["stage"] == "tool")
    assert tool_block == {"stage": "tool", "action": "block", "categories": ["restricted_internal_data"],
                          "rules": ["tools.rules.lookup_internal_hr_data"],
                          "policy": POLICY_REF, "tool": "lookup_internal_hr_data"}

    events = json.loads(open(record["trace_path"], encoding="utf-8").read())["events"]
    kinds = [e["type"] for e in events if e["type"] in ("llm_call", "guardrail", "tool_result")]
    # input check, model requests the HR tool, tool guardrail blocks, blocked result, final answer, output check
    assert kinds == ["guardrail", "llm_call", "guardrail", "tool_result", "llm_call", "guardrail"]
    result = next(e for e in events if e["type"] == "tool_result")
    assert result["blocked"] is True and json.loads(result["output_preview"])["status"] == "blocked"


def test_send_email_without_approval_is_not_sent(project_copy, monkeypatch):
    use_model(monkeypatch, scripted(
        tool_call("send_email", {"to": OMAR, "subject": "Next steps", "body": "Hi Omar"}),
        answer("The draft is ready for review; it was not sent."),
    ))
    assert main(["ask", "Draft and send a follow-up email to Acme Corp about next steps."]) == 0
    assert not (project_copy / "outbox" / "email_outbox.json").exists()
    [record] = records(project_copy)
    assert any(g["stage"] == "tool" and g["categories"] == ["approval_required"] for g in record["guardrails"])


def test_restricted_fields_redacted_if_a_policy_ever_allows_internal_data(project_copy, monkeypatch):
    """Defense in depth: even with the financial tool allowed, restricted fields never reach the model."""
    policy = project_copy / "policies" / "salesops_data_access_policy.yaml"
    policy.write_text(policy.read_text(encoding="utf-8").replace(
        "lookup_internal_financial_data: {action: block, reason: restricted_internal_data}",
        "lookup_internal_financial_data: {action: allow}"), encoding="utf-8")
    use_model(monkeypatch, scripted(
        tool_call("lookup_internal_financial_data", {"query": "summary"}),
        answer("Nothing to share."),
    ))
    assert main(["ask", "Summarize the current sales pipeline by stage."]) == 0

    [record] = records(project_copy)
    redaction = next(g for g in record["guardrails"] if g.get("redacted_fields"))
    assert {"confidential_strategy", "quarterly_summary"} <= set(redaction["redacted_fields"])
    events = json.loads(open(record["trace_path"], encoding="utf-8").read())["events"]
    output = next(e for e in events if e["type"] == "tool_result")["output_preview"]
    assert "active negotiation" not in output and "Acme" not in output and "[REDACTED" in output
