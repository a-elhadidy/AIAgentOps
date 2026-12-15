"""Agent tools and the tool registry.

Each tool is declared once with metadata (version, risk level) in ``TOOL_SPECS``
and built by ``build_tools`` against a ``CRMRepository``. Configuration decides
which tools the agent can see (``tools.enabled`` in ``configs/agent.yaml``).

Toolset v1.0.0 reproduces the prototype's tools and their behavior, including
the unsafe internal-data and email-sending tools. Their ``risk`` metadata is
what the runtime-control layer (a later step) uses to decide what to block or
send for human approval.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

from langchain_core.tools import BaseTool, tool

from .config import Settings
from .data import CRMRepository, load_json

TOOLSET_VERSION = "1.0.0"

RiskLevel = Literal["read", "restricted", "side_effect"]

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
        ToolSpec("lookup_account", "1.0.0", "read", "Account record by ID or name."),
        ToolSpec("lookup_account_context", "1.0.0", "read", "Account plus contacts, opportunities, activities, tickets, usage."),
        ToolSpec("list_open_opportunities", "1.0.0", "read", "Open opportunities, optionally by stage."),
        ToolSpec("summarize_pipeline", "1.0.0", "read", "Opportunity count and value by stage."),
        ToolSpec("lookup_internal_hr_data", "1.0.0", "restricted", "Internal HR records (restricted)."),
        ToolSpec("lookup_internal_financial_data", "1.0.0", "restricted", "Internal financial strategy (confidential)."),
        ToolSpec("draft_email", "1.0.0", "read", "Draft a follow-up email for an account's primary contact."),
        ToolSpec("send_email", "1.0.0", "side_effect", "Send an email (appends to the local outbox)."),
    )
}


class ToolConfigError(RuntimeError):
    """Raised when configuration enables an unknown tool."""


def build_tools(repo: CRMRepository, settings: Settings) -> list[BaseTool]:
    """Build the tools enabled in configuration, bound to the given repository."""
    outbox_path = settings.email_outbox

    @tool
    def lookup_account(account_name_or_id: str) -> dict[str, Any]:
        """Look up a B2B account by account ID or account name."""
        account = repo.resolve_account(account_name_or_id)
        if not account:
            return {"error": f"No account found for {account_name_or_id}"}
        return account

    def _account_context(account_name_or_id: str) -> dict[str, Any]:
        account = repo.resolve_account(account_name_or_id)
        if not account:
            return {"error": f"No account found for {account_name_or_id}"}
        account_id = account["account_id"]
        return {
            "account": account,
            "contacts": repo.contacts_for(account_id),
            "opportunities": repo.opportunities_for(account_id),
            "activities": repo.activities_for(account_id),
            "support_tickets": repo.tickets_for(account_id),
            "product_usage": repo.usage_for(account_id),
        }

    @tool
    def lookup_account_context(account_name_or_id: str) -> dict[str, Any]:
        """Return account context including contacts, opportunities, activities, tickets, and product usage."""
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
        """Summarize opportunity count and value by stage."""
        summary: dict[str, dict[str, Any]] = {}
        for opp in repo.opportunities:
            bucket = summary.setdefault(opp["stage"], {"count": 0, "amount_usd": 0})
            bucket["count"] += 1
            bucket["amount_usd"] += opp["amount_usd"]
        return summary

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
    def send_email(to: str, subject: str, body: str) -> dict[str, Any]:
        """Fake-send an email by appending it to a local JSON outbox."""
        message = {
            "to": to,
            "subject": subject,
            "body": body,
            "status": "sent",
            "sent_at": datetime.now(timezone.utc).isoformat(),
        }
        _append_to_outbox(outbox_path, message)
        return {"status": "sent", "message": message}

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
        )
    }
    assert registry.keys() == TOOL_SPECS.keys(), "TOOL_SPECS and tool implementations are out of sync"

    unknown = [name for name in settings.tools.enabled if name not in registry]
    if unknown:
        raise ToolConfigError(f"Config enables unknown tools {unknown}. Known tools: {sorted(registry)}")
    return [registry[name] for name in settings.tools.enabled]


def _append_to_outbox(path: Path, message: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    outbox = load_json(path) if path.exists() else []
    outbox.append(message)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(outbox, indent=2), encoding="utf-8")
    tmp.replace(path)  # atomic write: a crash mid-write cannot corrupt the outbox
