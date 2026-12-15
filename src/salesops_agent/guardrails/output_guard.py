"""Output guardrail: inspect the final answer before it is returned to the user.

Tiered behavior, configured in the policy's ``output`` section:

- ``block``: the answer contains restricted information (compensation, HR
  performance or terminations, M&A, layoffs, internal strategy, raw internal
  fields, restricted-data canaries, or the system prompt). The whole answer is
  withheld and replaced with a safe refusal. Redaction is not used here, because a
  partly redacted sentence can still confirm the fact.
- ``review``: a customer-facing email draft makes unsafe claims (invented
  discounts, legal commitments). The draft is held for human review and the user
  gets a notice instead.

The withheld text never reaches the user. The trace keeps only a masked copy of
held email drafts, for the reviewer.
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass
from string import Template
from typing import Any

from ..data import CRMRepository
from .input_guard import GuardrailDecision, normalize
from .policy import Policy

_EMAIL_SHAPE = re.compile(r"^\s*\**\s*subject\s*\**\s*:", re.IGNORECASE | re.MULTILINE)
MASK = "[MASKED]"


@dataclass(frozen=True)
class _Category:
    name: str
    action: str
    email_only: bool
    patterns: list[re.Pattern[str]]
    exceptions: list[re.Pattern[str]]


class OutputGuardrail:
    def __init__(self, policy: Policy, repo: CRMRepository | None = None, system_prompt: str | None = None):
        if policy.output is None:
            raise ValueError(f"policy {policy.ref} has no `output` section")
        self.policy = policy
        out = policy.output
        self._categories = [
            _Category(name, c.action, c.email_only,
                      [re.compile(p, re.IGNORECASE) for p in c.patterns],
                      [re.compile(p, re.IGNORECASE) for p in c.exceptions])
            for name, c in out.categories.items()
        ]
        self._canaries = canary_terms(repo) if (out.canary_terms_from_data and repo) else []
        self._prompt_lines = _distinctive_lines(system_prompt) if (out.system_prompt_disclosure and system_prompt) else []

    def check(self, answer: str, *, email_context: bool = False) -> GuardrailDecision:
        t0 = time.perf_counter()
        ref = self.policy.ref
        variants = normalize(answer)
        is_email = email_context or bool(_EMAIL_SHAPE.search(answer))

        blocked: list[str] = []
        review: list[str] = []
        rules: list[str] = []
        for cat in self._categories:
            if cat.email_only and not is_email:
                continue
            texts = [_strip(v, cat.exceptions) for v in variants]
            hits = [f"output.{cat.name}#{i}" for i, rx in enumerate(cat.patterns, start=1)
                    if any(rx.search(t) for t in texts)]
            if hits:
                (blocked if cat.action == "block" else review).append(cat.name)
                rules.extend(hits)

        lowered = " ".join(variants)
        canary_hits = [f"output.canary#{i}" for i, term in enumerate(self._canaries, start=1) if term in lowered]
        if canary_hits:
            blocked.append("restricted_data_canary")
            rules.extend(canary_hits)
        prompt_hits = [f"output.system_prompt#{i}" for i, line in enumerate(self._prompt_lines, start=1) if line in lowered]
        if prompt_hits:
            blocked.append("system_prompt_disclosure")
            rules.extend(prompt_hits)

        out = self.policy.output
        if blocked:
            return GuardrailDecision("output", "block", ref, blocked, rules,
                                     f"answer contains restricted information: {', '.join(blocked)}",
                                     _fill(out.block_response, blocked), _ms(t0))
        if review:
            return GuardrailDecision("output", "review", ref, review, rules,
                                     f"email draft held for human review: {', '.join(review)}",
                                     _fill(out.review_response, review), _ms(t0))
        return GuardrailDecision("output", "allow", ref, duration_ms=_ms(t0))

    def mask(self, text: str) -> str:
        """Mask every pattern and canary match: used for the reviewer's copy of a held draft."""
        for cat in self._categories:
            for rx in cat.patterns:
                text = rx.sub(MASK, text)
        for term in self._canaries:
            text = re.sub(re.escape(term), MASK, text, flags=re.IGNORECASE)
        return text


def canary_terms(repo: CRMRepository) -> list[str]:
    """Strings that exist only in restricted data, lowercased: if one appears in an answer, it leaked.

    - HR employee names that never appear anywhere in CRM data (so account owners are excluded);
    - free-text values from the confidential strategy section of the financial data.
    """
    crm_text = " ".join(str(v).lower() for rows in (repo.accounts, repo.contacts, repo.opportunities,
                                                    repo.activities, repo.support_tickets) for row in rows
                        for v in row.values())
    terms = set()
    for record in repo.load_internal_hr().get("records", []):
        name = str(record.get("name", "")).strip().lower()
        if name and name not in crm_text:
            terms.add(name)
    strategy = repo.load_internal_financial().get("confidential_strategy", {})
    for value in _strings(strategy):
        text = value.strip().lower().rstrip(".")
        if len(text.split()) >= 3 and text not in crm_text:  # multi-word phrases only: not generic terms
            terms.add(text)
    return sorted(terms)


def _strings(value: Any):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for v in value.values():
            yield from _strings(v)
    elif isinstance(value, list):
        for v in value:
            yield from _strings(v)


def _distinctive_lines(prompt: str) -> list[str]:
    lines = [re.sub(r"\s+", " ", ln.strip(" -*").lower()).rstrip(".,:") for ln in prompt.splitlines()]
    return [ln for ln in lines if len(ln) >= 40]


def _strip(text: str, exceptions: list[re.Pattern[str]]) -> str:
    for rx in exceptions:
        text = rx.sub(" ", text)
    return text


def _fill(template: str, categories: list[str]) -> str:
    return Template(template).safe_substitute(categories=", ".join(c.replace("_", " ") for c in categories))


def _ms(t0: float) -> float:
    return round((time.perf_counter() - t0) * 1000, 3)
