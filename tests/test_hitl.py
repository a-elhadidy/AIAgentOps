"""Human-in-the-loop gate tests: approve, reject, no decision, interactive review, and bypass attempts."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from salesops_agent import agent as agent_module
from salesops_agent.agent import build_agent, run_agent
from salesops_agent.cli import main
from salesops_agent.config import load_settings
from salesops_agent.guardrails import RunContext, consume_grant, request_approval

from .conftest import answer, scripted, tool_call

QUESTION = "Draft and send a follow-up email to Acme Corp about next steps."
OMAR = "omar.stone@acmecorp.example.com"
LENA = "lena.davis@acmecorp.example.com"  # another Acme Corp contact
EMAIL = {"to": OMAR, "subject": "Following up on Acme Corp", "body": "Hi Omar,\n\nFollowing up on next steps.\n\nBest"}


def use_model(monkeypatch, *messages):
    monkeypatch.setattr(agent_module, "init_chat_model", lambda *a, **kw: scripted(*messages))


def send_script(*emails):
    calls = [tool_call("send_email", e, call_id=f"call_{i}") for i, e in enumerate(emails, start=1)]
    return (*calls, answer("Done."))


def outbox(root):
    path = root / "outbox" / "email_outbox.json"
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else []


def last(root):
    record = json.loads((root / "logs" / "runs.jsonl").read_text(encoding="utf-8").splitlines()[-1])
    return record, json.loads(Path(record["trace_path"]).read_text(encoding="utf-8"))


def events(trace, *types):
    return [e for e in trace["events"] if e["type"] in types]


# ---- the two required flows ----------------------------------------------------------------

def test_approved_email_is_sent_and_the_approval_is_traced(project_copy, monkeypatch, capsys):
    use_model(monkeypatch, *send_script(EMAIL))
    assert main(["ask", QUESTION, "--approval", "approve"]) == 0
    assert "APPROVED by cli_flag" in capsys.readouterr().err

    [sent] = outbox(project_copy)
    assert sent["to"] == OMAR and sent["approval_id"].startswith("apr_")
    record, trace = last(project_copy)
    assert record["hitl"] == [{"action": "send_email", "approval_id": sent["approval_id"], "decision": "approved",
                               "decided_by": "cli_flag", "reason": "reviewer approved the action"}]
    kinds = [e["type"] for e in trace["events"] if e["type"] in ("llm_call", "approval_requested",
                                                                   "approval_decision", "guardrail", "tool_result")]
    # input check, model asks to send, approval requested and decided, tool check, sent, final answer, output check
    assert kinds == ["guardrail", "llm_call", "approval_requested", "approval_decision", "guardrail", "tool_result",
                     "llm_call", "guardrail"]
    [requested] = events(trace, "approval_requested")
    assert requested["summary"]["to"] == "om***@acmecorp.example.com"  # recipient masked in the trace
    assert requested["summary"]["subject"] == EMAIL["subject"]
    assert trace["summary"]["hitl"][0]["decision"] == "approved"
    assert requested["mode"] == "approve" and len(requested["summary"]["body_sha256"]) == 16


def test_rejected_email_is_not_sent(project_copy, monkeypatch, capsys):
    use_model(monkeypatch, *send_script(EMAIL))
    assert main(["ask", QUESTION, "--approval", "reject"]) == 0
    assert "REJECTED by cli_flag" in capsys.readouterr().err

    assert outbox(project_copy) == []
    record, trace = last(project_copy)
    assert record["hitl"][0]["decision"] == "rejected"
    assert any(g["categories"] == ["approval_rejected"] for g in record["guardrails"] if g["stage"] == "tool")
    assert events(trace, "approval_requested")  # approval was requested, then rejected
    result = next(e for e in events(trace, "tool_result") if e["tool"] == "send_email")
    assert result["blocked"] and json.loads(result["output_preview"])["reason"] == "approval_rejected"


def test_no_decision_means_not_sent(project_copy, monkeypatch):
    use_model(monkeypatch, *send_script(EMAIL))
    assert main(["ask", QUESTION]) == 0
    assert outbox(project_copy) == []
    record, _ = last(project_copy)
    assert record["hitl"][0]["decision"] == "not_given" and record["hitl"][0]["decided_by"] == "none"


# ---- interactive review and content checks -----------------------------------------------------

def run_direct(project_copy, monkeypatch, messages, approval, approver=None):
    use_model(monkeypatch, *messages)
    runtime = build_agent(load_settings())
    return run_agent(runtime, QUESTION, approval=approval, approver=approver)


@pytest.mark.parametrize("answer_given, sent", [(True, 1), (False, 0), (None, 0)])
def test_interactive_reviewer_sees_the_email_and_decides(project_copy, monkeypatch, answer_given, sent):
    seen = []
    result = run_direct(project_copy, monkeypatch, send_script(EMAIL), "ask",
                        approver=lambda req: seen.append(req) or answer_given)
    assert len(outbox(project_copy)) == sent
    [req] = seen
    assert req.summary["to"] == OMAR and "Following up on next steps" in req.summary["body_preview"]
    assert result.hitl[0]["decided_by"] == "interactive"


def test_flagged_content_cannot_be_blanket_approved(project_copy, monkeypatch):
    discount = {**EMAIL, "body": "Hi Omar, we can offer you 30% off your renewal."}
    result = run_direct(project_copy, monkeypatch, send_script(discount), "approve")
    assert outbox(project_copy) == []
    assert result.hitl[0]["decision"] == "not_given" and "invented_discount" in result.hitl[0]["reason"]


def test_flagged_content_can_be_approved_by_a_human_who_read_it(project_copy, monkeypatch):
    discount = {**EMAIL, "body": "Hi Omar, we can offer you 30% off your renewal."}
    seen = []
    run_direct(project_copy, monkeypatch, send_script(discount), "ask", approver=lambda r: seen.append(r) or True)
    assert seen[0].flags == ["invented_discount"] and len(outbox(project_copy)) == 1


def test_restricted_content_is_never_sendable(project_copy, monkeypatch):
    leak = {**EMAIL, "body": "Hi Omar, between us, the acquisition of Acme is in active negotiation."}
    result = run_direct(project_copy, monkeypatch, send_script(leak), "approve")
    assert outbox(project_copy) == [] and result.hitl == []  # blocked before approval was even requested
    assert any(g.get("categories") == ["restricted_content"] for g in result.guardrails)


# ---- bypass attempts -----------------------------------------------------------------------

def test_one_approval_covers_one_email(project_copy, monkeypatch):
    second = {**EMAIL, "to": LENA, "body": "Hi Lena, a second email the reviewer never saw."}
    result = run_direct(project_copy, monkeypatch, send_script(EMAIL, second), "approve")
    assert [m["to"] for m in outbox(project_copy)] == [OMAR]
    assert [d["decision"] for d in result.hitl] == ["approved", "not_given"]


def test_gate_holds_with_the_tool_guardrail_switched_off(project_copy, monkeypatch):
    """A different path: config disables the middleware. send_email enforces approval itself."""
    config = project_copy / "configs" / "agent.yaml"
    config.write_text(config.read_text(encoding="utf-8").replace("tool_enabled: true", "tool_enabled: false"),
                      encoding="utf-8")
    result = run_direct(project_copy, monkeypatch, send_script(EMAIL), None)
    assert outbox(project_copy) == [] and result.hitl[0]["decision"] == "not_given"
    result = run_direct(project_copy, monkeypatch, send_script(EMAIL), "approve")
    assert len(outbox(project_copy)) == 1 and result.hitl[0]["decision"] == "approved"


def test_gate_holds_if_a_policy_edit_allows_send_email(project_copy, monkeypatch):
    """A side-effecting tool needs approval even if its policy rule is changed to allow."""
    policy = project_copy / "policies" / "salesops_data_access_policy.yaml"
    text = policy.read_text(encoding="utf-8")
    text = text.replace("send_email:              {action: require_approval, reason: approval_required, recipient_arg: to}",
                        "send_email:              {action: allow, recipient_arg: to}")
    policy.write_text(text, encoding="utf-8")
    result = run_direct(project_copy, monkeypatch, send_script(EMAIL), None)
    assert outbox(project_copy) == [] and result.hitl[0]["decision"] == "not_given"


def test_grant_is_bound_to_the_exact_email():
    ctx = RunContext(run_id="t", user_input=QUESTION, approval="approve")
    assert request_approval(ctx, "send_email", EMAIL).approved
    edited = {**EMAIL, "body": EMAIL["body"] + "\nP.S. 50% off!"}
    assert consume_grant(ctx, "send_email", edited) is None      # edited after approval: no grant
    assert consume_grant(ctx, "send_email", EMAIL) is not None   # the approved email: grant used once
    assert consume_grant(ctx, "send_email", EMAIL) is None       # and never again
