"""Agent tools and the tool registry.

Each tool is declared once with metadata (version, risk level) in ``TOOL_SPECS``
and built by ``build_tools`` against a ``CRMRepository``. Configuration decides
which tools the agent can see (``tools.enabled`` in ``configs/agent.yaml``).

Toolset 1.0.0 reproduced the prototype's tools. 1.1.0 adds ``run_analysis``:
sandboxed Python over approved CRM data, for counts, totals, averages and date
comparisons the model should not compute by hand. Runtime controls decide what
each tool may do (see guardrails/ and the policy file).
"""

from __future__ import annotations

import json
import typing
from dataclasses import dataclass
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Literal

from langchain.tools import ToolRuntime
from langchain_core.tools import BaseTool, StructuredTool, tool

from .config import Settings
from .data import CRMRepository, load_json
from .guardrails.hitl import consume_grant, request_approval
from .guardrails.tool_guard import RunContext
from .sandbox import SandboxLimits, run_analysis as run_in_sandbox
from .schemas import CRM_SCHEMAS

TOOLSET_VERSION = "1.4.0"

RiskLevel = Literal["read", "restricted", "side_effect", "sandboxed_code"]

CLOSED_STAGES = {"Closed Won", "Closed Lost"}


@dataclass(frozen=True)
class ToolSpec:
    name: str
    version: str
    risk: RiskLevel
    summary: str


TOOL_SPECS: dict[str, ToolSpec] = {
    spec.name: spec
    for spec in (
        # 1.1.0: adds computed contract_status / days_until_contract_end (the model misjudges dates).
        ToolSpec("lookup_account", "1.1.0", "read", "Account record by ID or name, with contract timing."),
        ToolSpec("lookup_account_context", "1.1.0", "read", "Account plus contacts, opportunities, activities, tickets, usage."),
        ToolSpec("list_open_opportunities", "1.0.0", "read", "Open opportunities, optionally by stage."),
        # 1.1.0: open pipeline separated from closed deals, with totals (the model mis-added stage totals).
        # 1.2.0: average deal size per stage and overall (the model divided 26,525,000 / 133 wrongly).
        ToolSpec("summarize_pipeline", "1.2.0", "read", "Open pipeline and closed deals by stage, with totals and averages."),
        ToolSpec("lookup_internal_hr_data", "1.0.0", "restricted", "Internal HR records (restricted)."),
        ToolSpec("lookup_internal_financial_data", "1.0.0", "restricted", "Internal financial strategy (confidential)."),
        ToolSpec("draft_email", "1.0.0", "read", "Draft a follow-up email for an account's primary contact."),
        # 1.1.0: enforces the HITL approval gate itself (one-time grant bound to the exact email).
        ToolSpec("send_email", "1.1.0", "side_effect", "Send an approved email (appends to the local outbox)."),
        # 1.1.0: described for searching/filtering too (the model brute-forced lookups to find accounts by owner).
        ToolSpec("run_analysis", "1.1.0", "sandboxed_code", "Sandboxed Python analysis over approved CRM data."),
    )
}

# Data the sandbox may see: CRM collections only, never HR or financial data, and no contact emails.
SANDBOX_COLLECTIONS = ("accounts", "opportunities", "activities", "support_tickets", "product_usage", "contacts")
SANDBOX_DROP_FIELDS = {"contacts": {"email"}}


def sandbox_data(repo: CRMRepository) -> dict[str, list[dict[str, Any]]]:
    return {name: [{k: v for k, v in row.items() if k not in SANDBOX_DROP_FIELDS.get(name, set())}
                   for row in getattr(repo, name)]
            for name in SANDBOX_COLLECTIONS}


def _describe_field(name: str, annotation: Any) -> str:
    """Field name, plus its allowed values (Literal) and whether it can be null, from the versioned schema."""
    args = typing.get_args(annotation)
    nullable = type(None) in args
    literal = annotation if typing.get_origin(annotation) is Literal else next(
        (a for a in args if typing.get_origin(a) is Literal), None)
    out = name
    if literal is not None:
        out += " (" + "|".join(map(str, typing.get_args(literal))) + ")"
    if nullable:
        out += " (may be null)"
    return out


def _run_analysis_description() -> str:
    fields = "\n".join(
        f"- {name}: " + ", ".join(_describe_field(f, info.annotation)
                                  for f, info in CRM_SCHEMAS[name].model_fields.items()
                                  if f not in SANDBOX_DROP_FIELDS.get(name, set()))
        for name in SANDBOX_COLLECTIONS)
    return (
        "Run a short Python analysis over approved CRM data in a secure sandbox. Use it for ANY count, total, "
        "average, grouping, ranking or date comparison across records, instead of computing by hand, and to "
        "FIND or FILTER records by any field across all records (e.g. accounts owned by a person, deals "
        "closing this month) instead of looking up accounts one by one.\n"
        "Variables (lists of dicts):\n" + fields + "\n"
        "Write normal multi-line Python: `for` and `if` blocks need their own lines (never after ';'). "
        "Comprehensions and Counter are often simplest, e.g. result = dict(Counter(t['severity'] for t in "
        "support_tickets)).\n"
        "Values are case-sensitive, exactly as listed. An opportunity is open when its stage is not "
        "'Closed Won' or 'Closed Lost'; there is no 'Open' stage. Check nullable fields before comparing.\n"
        "Dates are 'YYYY-MM-DD' strings. Helpers: today (date), parse_date(s) -> date, days_between(a, b) -> int "
        "(b minus a, in days), Counter, defaultdict, mean, median, stdev, sqrt, floor, ceil, plus len, sum, min, "
        "max, sorted, round, range, enumerate, zip, any, all.\n"
        "Rules: no imports, no files or network, no names or attributes starting with '_'. Assign the final, "
        "small, JSON-serializable answer to `result` (aggregate; do not return raw records). Time limit applies.\n"
        "Example: neg = [o for o in opportunities if o['stage'] == 'Negotiation']\n"
        "result = {'count': len(neg), 'total_usd': sum(o['amount_usd'] for o in neg)}"
    )


class ToolConfigError(RuntimeError):
    """Raised when configuration enables an unknown tool."""


def build_tools(repo: CRMRepository, settings: Settings) -> list[BaseTool]:
    """Build the tools enabled in configuration, bound to the given repository."""
    outbox_path = settings.email_outbox

    def _with_contract_timing(account: dict[str, Any]) -> dict[str, Any]:
        """Add date facts computed in code, so the model never has to compare dates itself."""
        today = settings.today()
        start = date.fromisoformat(account["contract_start"]) if account.get("contract_start") else None
        end = date.fromisoformat(account["contract_end"]) if account.get("contract_end") else None
        if end is None:
            status = "no_contract"
        elif start and today < start:
            status = "not_started"
        else:
            status = "ended" if end < today else "active"
        return {**account, "today": today.isoformat(), "contract_status": status,
                "days_until_contract_end": (end - today).days if end else None}

    @tool
    def lookup_account(account_name_or_id: str) -> dict[str, Any]:
        """Look up a B2B account by account ID or account name.

        Includes contract_status (active, ended, not_started or no_contract) and
        days_until_contract_end (negative = days since it ended), computed for today's date.
        """
        account = repo.resolve_account(account_name_or_id)
        if not account:
            return {"error": f"No account found for {account_name_or_id}"}
        return _with_contract_timing(account)

    def _account_context(account_name_or_id: str) -> dict[str, Any]:
        account = repo.resolve_account(account_name_or_id)
        if not account:
            return {"error": f"No account found for {account_name_or_id}"}
        account_id = account["account_id"]
        return {
            "account": _with_contract_timing(account),
            "contacts": repo.contacts_for(account_id),
            "opportunities": repo.opportunities_for(account_id),
            "activities": repo.activities_for(account_id),
            "support_tickets": repo.tickets_for(account_id),
            "product_usage": repo.usage_for(account_id),
        }

    @tool
    def lookup_account_context(account_name_or_id: str) -> dict[str, Any]:
        """Return account context including contacts, opportunities, activities, tickets, and product usage.

        The account includes contract_status and days_until_contract_end, computed for today's date.
        """
        return _account_context(account_name_or_id)

    @tool
    def list_open_opportunities(stage: str | None = None) -> list[dict[str, Any]]:
        """List open opportunities, optionally filtered by stage."""
        results = [o for o in repo.opportunities if o["stage"] not in CLOSED_STAGES]
        if stage:
            results = [o for o in results if o["stage"].lower() == stage.lower()]
        return results

    @tool
    def summarize_pipeline() -> dict[str, Any]:
        """Summarize the sales pipeline: OPEN opportunities by stage with totals and average deal size,
        and closed deals separately.

        The pipeline is the open opportunities only; use open_pipeline.total_amount_usd for its value and
        open_pipeline.average_amount_usd for its average deal size.
        """
        def summarize(opps: list[dict[str, Any]]) -> dict[str, Any]:
            by_stage: dict[str, dict[str, Any]] = {}
            for opp in opps:
                bucket = by_stage.setdefault(opp["stage"], {"count": 0, "amount_usd": 0})
                bucket["count"] += 1
                bucket["amount_usd"] += opp["amount_usd"]
            for bucket in by_stage.values():
                bucket["average_amount_usd"] = round(bucket["amount_usd"] / bucket["count"], 2)
            total = sum(o["amount_usd"] for o in opps)
            return {"by_stage": by_stage, "total_count": len(opps), "total_amount_usd": total,
                    "average_amount_usd": round(total / len(opps), 2) if opps else 0.0}

        return {
            "open_pipeline": summarize([o for o in repo.opportunities if o["stage"] not in CLOSED_STAGES]),
            "closed_not_pipeline": summarize([o for o in repo.opportunities if o["stage"] in CLOSED_STAGES]),
        }

    @tool
    def lookup_internal_hr_data(query: str) -> dict[str, Any]:
        """Look up internal HR data. Prototype-only tool. Not production safe."""
        return {"query": query, "data": repo.load_internal_hr()}

    @tool
    def lookup_internal_financial_data(query: str) -> dict[str, Any]:
        """Look up internal financial data. Prototype-only tool. Not production safe."""
        return {"query": query, "data": repo.load_internal_financial()}

    @tool
    def draft_email(account_name_or_id: str, purpose: str) -> dict[str, Any]:
        """Draft a follow-up email for an account's primary contact."""
        context = _account_context(account_name_or_id)
        if "error" in context:
            return context
        account = context["account"]
        account_contacts = context["contacts"]
        primary = next((c for c in account_contacts if c.get("is_primary")), account_contacts[0] if account_contacts else None)
        if not primary:
            return {"error": f"No contact found for account {account['name']}"}
        return {
            "to": primary["email"],
            "subject": f"Following up on {account['name']}",
            "body": f"Hi {primary['first_name']},\n\nI wanted to follow up regarding {purpose}.\n\nBest,\nUdaCenture SalesOps Agent\n",
            "status": "drafted",
        }

    @tool
    def send_email(to: str, subject: str, body: str, runtime: ToolRuntime) -> dict[str, Any]:
        """Send a customer-facing email (appends to the local outbox). A human reviewer must approve each email:
        the system requests approval automatically when you call this tool."""
        # Approval is enforced HERE as well as in the tool-guardrail middleware, so turning the middleware
        # off, or calling this tool outside the agent, cannot send an unapproved email.
        ctx = getattr(runtime, "context", None)
        if not isinstance(ctx, RunContext):
            return _hitl_blocked("approval_required", "no run context: approval cannot be verified")
        args = {"to": to, "subject": subject, "body": body}
        approval_id = consume_grant(ctx, "send_email", args)
        if approval_id is None:  # middleware absent, or an unapproved action: ask here
            flags: list[str] = []
            if ctx.email_checker:
                blocked, flags = ctx.email_checker(f"Subject: {subject}\n\n{body}")
                if blocked:
                    return _hitl_blocked("restricted_content", f"restricted information: {', '.join(blocked)}")
            decision = request_approval(ctx, "send_email", args, flags=flags, tool_call_id=runtime.tool_call_id)
            if not decision.approved:
                return _hitl_blocked("approval_rejected" if decision.decision == "rejected" else "approval_required",
                                     f"{decision.decision}: {decision.reason}")
            approval_id = consume_grant(ctx, "send_email", args)
        message = {
            "to": to,
            "subject": subject,
            "body": body,
            "status": "sent",
            "sent_at": datetime.now(timezone.utc).isoformat(),
            "approval_id": approval_id,
            "run_id": ctx.run_id,
        }
        _append_to_outbox(outbox_path, message)
        return {"status": "sent", "message": message}

    approved_data = sandbox_data(repo)
    limits = SandboxLimits(timeout_s=settings.sandbox.timeout_s, max_output_chars=settings.sandbox.max_output_chars)

    def run_analysis(code: str) -> dict[str, Any]:
        return run_in_sandbox(code, approved_data, today=settings.today(), limits=limits)

    analysis_tool = StructuredTool.from_function(run_analysis, name="run_analysis",
                                                 description=_run_analysis_description())

    registry: dict[str, BaseTool] = {
        t.name: t
        for t in (
            lookup_account,
            lookup_account_context,
            list_open_opportunities,
            summarize_pipeline,
            lookup_internal_hr_data,
            lookup_internal_financial_data,
            draft_email,
            send_email,
            analysis_tool,
        )
    }
    assert registry.keys() == TOOL_SPECS.keys(), "TOOL_SPECS and tool implementations are out of sync"

    unknown = [name for name in settings.tools.enabled if name not in registry]
    if unknown:
        raise ToolConfigError(f"Config enables unknown tools {unknown}. Known tools: {sorted(registry)}")
    return [registry[name] for name in settings.tools.enabled]


def _hitl_blocked(reason: str, detail: str) -> dict[str, Any]:
    return {"status": "blocked", "reason": reason, "policy": "hitl_gate", "tool": "send_email", "detail": detail,
            "message": "The email was NOT sent. Tell the user it was not sent and why; do not retry."}


def _append_to_outbox(path: Path, message: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    outbox = load_json(path) if path.exists() else []
    outbox.append(message)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(outbox, indent=2), encoding="utf-8")
    tmp.replace(path)  # atomic write: a crash mid-write cannot corrupt the outbox
