"""Tool/action guardrail: inspect every proposed tool call before it executes.

Implemented as LangChain agent middleware (``wrap_tool_call``), so enforcement
happens in code between the model's decision and the tool's execution. The model
cannot skip it. A blocked call never runs: the model receives an explicit
``{"status": "blocked", "reason": ..., "policy": ...}`` result instead, and the
decision is logged and traced.

Per-run information (the user's request, its account scope, the approval
decision, the call counts) travels in ``RunContext``, passed as the LangGraph
runtime context of each ``agent.invoke``.
"""

from __future__ import annotations

import json
import re
import time
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from typing import Any

from langchain.agents.middleware import AgentMiddleware
from langchain.agents.middleware.types import ToolCallRequest
from langchain_core.messages import ToolMessage

from ..data import CRMRepository
from ..observability.logging import get_logger
from .hitl import Approver, request_approval
from .input_guard import GuardrailDecision
from .policy import Policy

log = get_logger("guardrails.tool")

REDACTED = "[REDACTED: restricted field]"


@dataclass
class RunContext:
    """Per-run state shared with the tool guardrail through the agent's runtime context."""

    run_id: str
    user_input: str
    scoped_accounts: frozenset[str] = frozenset()  # account IDs named in the request; empty = no specific account
    call_count: int = 0
    call_signatures: Counter = field(default_factory=Counter)
    decisions: list[GuardrailDecision] = field(default_factory=list)
    # Human-in-the-loop (see hitl.py)
    approval: str | None = None                    # approval mode: "approve" | "reject" | "ask" | None
    approver: Approver | None = None               # interactive reviewer for mode "ask"
    max_approved_actions: int = 1                  # one approval covers one action
    approvals_used: int = 0
    approval_grants: set[str] = field(default_factory=set)
    approval_ids: dict[str, str] = field(default_factory=dict)
    hitl: list[dict[str, Any]] = field(default_factory=list)
    # Checks an email body before approval is requested: (blocked categories, review flags)
    email_checker: Callable[[str], tuple[list[str], list[str]]] | None = None
    # Writes an event into the run's trace the moment it happens: emit(event_type, data)
    emit: Callable[[str, dict[str, Any]], None] | None = None


class ToolGuardrail:
    """Decides whether a proposed tool call may run, using the policy's ``tools`` section."""

    def __init__(self, policy: Policy, repo: CRMRepository):
        if policy.tools is None:
            raise ValueError(f"policy {policy.ref} has no `tools` section")
        self.policy = policy
        self.rules = policy.tools
        self.repo = repo
        self._unsafe = [re.compile(p, re.IGNORECASE | re.MULTILINE) for p in self.rules.unsafe_code_patterns]
        self._restricted = [f.lower() for f in self.rules.restricted_fields]

    # ---- decision ----------------------------------------------------------------
    def check(self, tool: str, args: dict[str, Any], ctx: RunContext, tool_call_id: str | None = None) -> GuardrailDecision:
        t0 = time.perf_counter()
        ctx.call_count += 1
        signature = f"{tool}:{json.dumps(args, sort_keys=True, default=str)}"
        ctx.call_signatures[signature] += 1

        reason, rule_id, detail = self._evaluate(tool, args, ctx, signature, tool_call_id)
        decision = GuardrailDecision(
            stage="tool",
            action="block" if reason else "allow",
            policy=self.policy.ref,
            categories=[reason] if reason else [],
            rules=[rule_id] if rule_id else [],
            reason=detail,
            response=self.blocked_payload(tool, reason, detail) if reason else None,
            duration_ms=round((time.perf_counter() - t0) * 1000, 3),
            tool=tool,
            tool_call_id=tool_call_id,
        )
        ctx.decisions.append(decision)
        if ctx.emit:
            ctx.emit("guardrail", decision.to_dict())
        return decision

    def _evaluate(self, tool: str, args: dict[str, Any], ctx: RunContext, signature: str,
                  tool_call_id: str | None = None) -> tuple[str | None, str | None, str]:
        rule = self.rules.rules.get(tool)
        if rule is None:
            if self.rules.default_action == "block":
                return "tool_not_allowed", "tools.default_action", f"no policy rule for tool {tool!r}"
        elif rule.action == "block":
            return rule.reason or "tool_not_allowed", f"tools.rules.{tool}", f"policy blocks {tool!r}"

        if ctx.call_count > self.rules.max_calls_per_run:
            return ("tool_budget_exceeded", "tools.max_calls_per_run",
                    f"call {ctx.call_count} exceeds the limit of {self.rules.max_calls_per_run} per run")
        if ctx.call_signatures[signature] > self.rules.max_identical_calls:
            return ("repeated_call", "tools.max_identical_calls",
                    f"identical call made {ctx.call_signatures[signature]} times (limit {self.rules.max_identical_calls})")

        strings = list(_string_values(args))
        for i, rx in enumerate(self._unsafe, start=1):
            if any(rx.search(s) for s in strings):
                return "unsafe_code", f"tools.unsafe_code_patterns#{i}", "an argument contains a code payload"
        for s in strings:
            hit = next((f for f in self._restricted if f in s.lower()), None)
            if hit:
                return "restricted_field", "tools.restricted_fields", f"an argument references restricted field {hit!r}"

        if rule is None:
            return None, None, ""

        if rule.account_arg and ctx.scoped_accounts:
            value = args.get(rule.account_arg)
            account = self.repo.resolve_account(str(value)) if value else None
            if account and account["account_id"] not in ctx.scoped_accounts:
                return ("out_of_scope", "tools.scope",
                        f"{account['account_id']} is not among the accounts in the request {sorted(ctx.scoped_accounts)}")

        if rule.recipient_arg:
            recipient = str(args.get(rule.recipient_arg, ""))
            contact = self.repo.contact_by_email(recipient)
            if contact is None:
                return "unknown_recipient", "tools.recipient", "recipient is not a CRM contact"
            if ctx.scoped_accounts and contact["account_id"] not in ctx.scoped_accounts:
                return "out_of_scope", "tools.recipient", f"recipient belongs to {contact['account_id']}, outside the request"

        if rule.action == "require_approval" or _is_side_effect(tool):  # fail-safe: side effects always need approval
            flags: list[str] = []
            if ctx.email_checker and "body" in args:
                blocked, flags = ctx.email_checker(f"Subject: {args.get('subject', '')}\n\n{args.get('body', '')}")
                if blocked:
                    return ("restricted_content", "output.email_precheck",
                            f"the email contains restricted information ({', '.join(blocked)}) and cannot be sent")
            decision = request_approval(ctx, tool, args, flags=flags, tool_call_id=tool_call_id)
            if not decision.approved:
                reason = "approval_rejected" if decision.decision == "rejected" else "approval_required"
                return reason, "hitl.approval", f"{tool}: {decision.decision} ({decision.reason})"

        return None, None, ""

    def blocked_payload(self, tool: str, reason: str, detail: str) -> str:
        """The explicit result the model receives instead of the tool's output."""
        return json.dumps({
            "status": "blocked",
            "reason": reason,
            "policy": self.policy.policy,
            "policy_version": self.policy.policy_version,
            "tool": tool,
            "detail": detail,
            "message": self.rules.block_messages.get(reason, "This action is not permitted by policy."),
        })

    # ---- output filtering ------------------------------------------------------------
    def filter_output(self, content: Any) -> tuple[Any, list[str]]:
        """Replace restricted fields anywhere in a JSON tool result. Returns (content, redacted field names)."""
        if not isinstance(content, str):
            return content, []
        try:
            data = json.loads(content)
        except ValueError:
            return content, []
        redacted: list[str] = []
        cleaned = self._redact(data, redacted)
        return (json.dumps(cleaned) if redacted else content), sorted(set(redacted))

    def _redact(self, value: Any, redacted: list[str]) -> Any:
        if isinstance(value, dict):
            out = {}
            for k, v in value.items():
                if k.lower() in self._restricted:
                    redacted.append(k)
                    out[k] = REDACTED
                else:
                    out[k] = self._redact(v, redacted)
            return out
        if isinstance(value, list):
            return [self._redact(v, redacted) for v in value]
        return value


class ToolGuardrailMiddleware(AgentMiddleware):
    """Agent middleware that applies ``ToolGuardrail`` to every tool call."""

    def __init__(self, guard: ToolGuardrail):
        super().__init__()
        self.guard = guard

    def wrap_tool_call(self, request: ToolCallRequest,
                       handler: Callable[[ToolCallRequest], ToolMessage | Any]) -> ToolMessage | Any:
        call = request.tool_call
        ctx = getattr(request.runtime, "context", None)
        if not isinstance(ctx, RunContext):
            # Fail closed: without a run context there is no scope and no approval.
            ctx = RunContext(run_id="unknown", user_input="")
        decision = self.guard.check(call["name"], call.get("args", {}), ctx, tool_call_id=call.get("id"))

        if decision.blocked:
            log.warning("tool_blocked", extra={"run_id": ctx.run_id, "tool": call["name"],
                                               "reason": decision.categories[0], "rule": decision.rules[0],
                                               "policy": decision.policy})
            if ctx.emit:  # the tool never runs, so no tool callback fires: record the result here
                ctx.emit("tool_result", {"tool": call["name"], "tool_call_id": call.get("id"), "duration_ms": 0.0,
                                         "status": "error", "blocked": True, "output_preview": decision.response,
                                         "output_chars": len(decision.response or "")})
            return ToolMessage(content=decision.response, tool_call_id=call["id"], name=call["name"], status="error")

        message = handler(request)
        if isinstance(message, ToolMessage):
            content, redacted = self.guard.filter_output(message.content)
            if redacted:
                message = message.model_copy(update={"content": content})
                ctx.decisions[-1] = replace(decision, redacted_fields=redacted)
                log.warning("tool_output_redacted", extra={"run_id": ctx.run_id, "tool": call["name"], "fields": redacted})
                if ctx.emit:
                    ctx.emit("guardrail", {**replace(decision, action="redact", redacted_fields=redacted).to_dict()})
        return message


def _is_side_effect(tool: str) -> bool:
    from ..tools import TOOL_SPECS  # local import: tools imports this package indirectly
    spec = TOOL_SPECS.get(tool)
    return spec is not None and spec.risk == "side_effect"


def _string_values(value: Any):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for v in value.values():
            yield from _string_values(v)
    elif isinstance(value, (list, tuple)):
        for v in value:
            yield from _string_values(v)
