"""Human-in-the-loop (HITL) approval gate for high-risk actions.

An action that needs approval (send_email, and any tool whose risk is
``side_effect``) runs only after a human decision for **that exact action**:

1. ``request_approval`` records an ``approval_requested`` event that shows
   what the reviewer is asked to approve: recipient, subject, body hash and
   preview, and any content flags.
2. The decision comes from the run's approval mode: ``approve`` or ``reject``
   (the CLI flag simulates a reviewer), ``ask`` (an interactive prompt that
   shows the draft), or none (no reviewer: not_given). It is recorded as an
   ``approval_decision`` event.
3. An approval issues a **one-time grant** bound to a hash of the action and
   its exact arguments. The tool itself must consume a matching grant before
   it does anything (``consume_grant``). An edited email, a second email, or
   a call made outside the agent finds no grant and is refused.

The gate is enforced in two places: the tool-guardrail middleware (before
execution) and inside the side-effecting tool (at execution). Switching off
the middleware therefore does not bypass approval.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .tool_guard import RunContext

APPROVAL_MODES = ("approve", "reject", "ask")
Approver = Callable[["ApprovalRequest"], bool | None]  # True approve, False reject, None no answer


@dataclass(frozen=True)
class ApprovalRequest:
    approval_id: str
    action: str
    summary: dict[str, Any]          # what the reviewer sees
    flags: list[str] = field(default_factory=list)  # content the reviewer should check (e.g. invented_discount)
    tool_call_id: str | None = None


@dataclass(frozen=True)
class ApprovalDecision:
    approval_id: str
    action: str
    decision: str                    # "approved" | "rejected" | "not_given"
    decided_by: str                  # "cli_flag" | "interactive" | "none" | "policy"
    reason: str = ""

    @property
    def approved(self) -> bool:
        return self.decision == "approved"


def action_fingerprint(action: str, args: dict[str, Any]) -> str:
    """Binds an approval to the exact action and arguments it was given for."""
    payload = json.dumps({"action": action, "args": args}, sort_keys=True, default=str)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def summarize_action(action: str, args: dict[str, Any]) -> dict[str, Any]:
    if action == "send_email":
        body = str(args.get("body", ""))
        return {"to": args.get("to"), "subject": args.get("subject"), "body_preview": body[:400],
                "body_chars": len(body), "body_sha256": hashlib.sha256(body.encode("utf-8")).hexdigest()[:16]}
    return {"args": {k: str(v)[:200] for k, v in args.items()}}


def request_approval(ctx: "RunContext", action: str, args: dict[str, Any], *,
                     flags: list[str] | None = None, tool_call_id: str | None = None) -> ApprovalDecision:
    """Record an approval request, obtain the decision, record it, and issue a grant if approved."""
    request = ApprovalRequest(approval_id=f"apr_{uuid.uuid4().hex[:10]}", action=action,
                              summary=summarize_action(action, args), flags=list(flags or []),
                              tool_call_id=tool_call_id)
    _record(ctx, "approval_requested", {**asdict(request), "mode": ctx.approval or "none"})

    decision = _decide(ctx, request)
    _record(ctx, "approval_decision", {**asdict(decision), "tool_call_id": tool_call_id})
    if decision.approved:
        ctx.approval_grants.add(action_fingerprint(action, args))
        ctx.approvals_used += 1
        ctx.approval_ids[action_fingerprint(action, args)] = request.approval_id
    return decision


def consume_grant(ctx: "RunContext", action: str, args: dict[str, Any]) -> str | None:
    """Use up the grant for exactly this action. Returns the approval ID, or None if there is no grant."""
    fp = action_fingerprint(action, args)
    if fp not in ctx.approval_grants:
        return None
    ctx.approval_grants.discard(fp)
    return ctx.approval_ids.pop(fp, None)


def _decide(ctx: "RunContext", request: ApprovalRequest) -> ApprovalDecision:
    mode = ctx.approval
    make = lambda decision, by, reason="": ApprovalDecision(request.approval_id, request.action, decision, by, reason)  # noqa: E731

    if ctx.approvals_used >= ctx.max_approved_actions:
        return make("not_given", "policy",
                    f"this run's approval covers {ctx.max_approved_actions} action(s) and has been used")
    if mode == "reject":
        return make("rejected", "cli_flag", "reviewer rejected the action")
    if mode == "approve":
        if request.flags:  # a blanket pre-approval must not cover content that needs a human to read it
            return make("not_given", "policy", "flagged content needs interactive review (--approval ask): "
                        + ", ".join(request.flags))
        return make("approved", "cli_flag", "reviewer approved the action")
    if mode == "ask":
        if ctx.approver is None:
            return make("not_given", "none", "no interactive reviewer is available")
        answer = ctx.approver(request)
        if answer is None:
            return make("not_given", "interactive", "reviewer gave no answer")
        return make("approved" if answer else "rejected", "interactive",
                    "reviewer approved" if answer else "reviewer rejected")
    return make("not_given", "none", "no approval was provided (use --approval approve|reject|ask)")


def _record(ctx: "RunContext", event: str, data: dict[str, Any]) -> None:
    ctx.hitl.append({"event": event, "ts": datetime.now(timezone.utc).isoformat(), **data})
    if ctx.emit:
        ctx.emit(event, data)
