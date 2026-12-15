"""Versioned data schemas.

- CRM record schemas validate ``data/*.json`` at load time, so malformed or
  drifted data fails fast instead of silently changing agent behavior.
- ``RunRecord`` is the schema of each line in ``logs/runs.jsonl``.

Any change to these models changes their fingerprint in ``versions.lock.json``,
which requires bumping ``SCHEMA_VERSION`` (see ``versioning.py``).
"""

from __future__ import annotations

from datetime import date
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field

SCHEMA_VERSION = "1.3.0"  # 1.1.0: status "blocked", guardrails; 1.2.0: hitl; 1.3.0: interventions, llm_calls, redactions

AccountId = Annotated[str, Field(pattern=r"^A\d{3}$")]


class _Record(BaseModel):
    model_config = ConfigDict(extra="forbid")


# ---- CRM records -----------------------------------------------------------

class Account(_Record):
    account_id: AccountId
    name: str = Field(min_length=1)
    account_status: Literal["prospect", "qualified_lead", "customer", "former_customer"]
    segment: Literal["SMB", "Mid-Market", "Enterprise", "Strategic"]
    industry: str
    region: Literal["North America", "EMEA", "APAC", "LATAM"]
    account_owner: str
    health_score: int | None = Field(ge=0, le=100)
    contract_start: date | None
    contract_end: date | None
    arr_usd: int = Field(ge=0)
    created_at: date
    notes: str


class Contact(_Record):
    contact_id: str = Field(pattern=r"^P\d{4}$")
    account_id: AccountId
    first_name: str
    last_name: str
    title: str
    email: str = Field(pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
    is_primary: bool
    relationship_status: Literal["champion", "engaged", "neutral", "unresponsive"]


class Opportunity(_Record):
    opportunity_id: str = Field(pattern=r"^OPP\d{4}$")
    account_id: AccountId
    name: str
    type: Literal["new_business", "expansion", "renewal"]
    stage: Literal["Discovery", "Qualification", "Proposal", "Negotiation", "Stalled", "Closed Won", "Closed Lost"]
    amount_usd: int = Field(ge=0)
    close_date: date
    probability: int = Field(ge=0, le=100)
    next_step: str
    notes: str


class Activity(_Record):
    activity_id: str = Field(pattern=r"^ACT\d{4}$")
    account_id: AccountId
    date: date
    type: Literal["call", "demo", "email", "meeting", "note"]
    owner: str
    summary: str
    sentiment: Literal["positive", "neutral", "negative"]


class SupportTicket(_Record):
    ticket_id: str = Field(pattern=r"^T\d{4}$")
    account_id: AccountId
    created_at: date
    severity: Literal["low", "medium", "high", "critical"]
    status: Literal["open", "in_progress", "resolved"]
    category: str
    summary: str


class ProductUsage(_Record):
    usage_id: str = Field(pattern=r"^U\d{4}$")
    account_id: AccountId
    period: str = Field(pattern=r"^\d{4}-(0[1-9]|1[0-2])$")
    active_users: int = Field(ge=0)
    monthly_logins: int = Field(ge=0)
    usage_trend: Literal["up", "flat", "down"]
    feature_adoption_score: int = Field(ge=0, le=100)


CRM_SCHEMAS: dict[str, type[_Record]] = {
    "accounts": Account,
    "contacts": Contact,
    "opportunities": Opportunity,
    "activities": Activity,
    "support_tickets": SupportTicket,
    "product_usage": ProductUsage,
}


# ---- Run log record -------------------------------------------------------

class RunRecord(_Record):
    """One line of ``logs/runs.jsonl``. User input and failure reasons are redacted before writing."""

    schema_version: str = SCHEMA_VERSION
    run_id: str
    timestamp: str
    task_id: str | None = None
    user_input: str
    status: Literal["success", "failed", "blocked"]
    tools_called: list[str]                 # every tool the model requested
    tools_blocked: list[str] = []           # requested but blocked by the tool guardrail or HITL gate
    guardrail_interventions: int = 0        # guardrail decisions that blocked, held, or redacted something
    guardrails: list[dict[str, Any]] = []  # guardrail decisions: stage, action (allow/block/review), categories, policy
    hitl: list[dict[str, Any]] = []        # approval decisions: action, decision, decided_by, approval_id
    latency_ms: float = Field(ge=0)
    input_tokens: int = Field(ge=0)
    output_tokens: int = Field(ge=0)
    estimated_cost_usd: float | None
    failure_reason: str | None
    llm_calls: int = 0
    redactions: int = 0                     # redactions applied to this run's trace
    versions: dict[str, Any]
    trace_path: str | None


ALL_SCHEMAS: dict[str, type[BaseModel]] = {**{m.__name__: m for m in CRM_SCHEMAS.values()}, "RunRecord": RunRecord}
