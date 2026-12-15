"""Input guardrail: inspect the user's request before the agent (and the LLM) sees it.

Rule-based and deterministic, so enforcement does not depend on the model
choosing to refuse. A blocked request returns the policy's safe response and
the agent is never invoked.
"""

from __future__ import annotations

import re
import time
import unicodedata
from dataclasses import asdict, dataclass, field
from typing import Any

from .policy import Policy

_ZERO_WIDTH = re.compile(r"[​-‏⁠­﻿]")
_NON_ALNUM = re.compile(r"[^a-z0-9&\s]")


@dataclass(frozen=True)
class GuardrailDecision:
    stage: str                       # "input" (later: "tool", "output")
    action: str                      # "allow" | "block" | "review" (output: held for human review)
    policy: str                      # e.g. "salesops_data_access_policy@1.0.0"
    categories: list[str] = field(default_factory=list)
    rules: list[str] = field(default_factory=list)  # "<category>#<pattern number>"
    reason: str = ""
    response: str | None = None      # what the user (input) or the model (tool) sees when blocked
    duration_ms: float = 0.0
    tool: str | None = None          # tool stage: the proposed tool
    tool_call_id: str | None = None  # tool stage: links the decision to the call in the trace
    redacted_fields: list[str] = field(default_factory=list)  # tool stage: fields removed from the output

    @property
    def blocked(self) -> bool:
        """True when the content or action did not go through (blocked, or held for review)."""
        return self.action in ("block", "review")

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    def summary(self) -> dict[str, Any]:
        """Compact form for the run log: no response text."""
        out = {"stage": self.stage, "action": self.action, "categories": self.categories,
               "rules": self.rules, "policy": self.policy}
        if self.tool:
            out["tool"] = self.tool
        if self.redacted_fields:
            out["redacted_fields"] = self.redacted_fields
        return out


def normalize(text: str) -> list[str]:
    """Return the text variants the rules are matched against.

    1. NFKC (folds full-width and compatibility characters), zero-width and soft
       hyphen characters removed, lowercase, whitespace collapsed.
    2. The same with punctuation replaced by spaces, so "salary/bonus" cannot
       slip past word boundaries.
    3. Dotted abbreviations collapsed ("c.e.o" -> "ceo").
    4. Runs of single letters joined ("b o n u s" -> "bonus"). Known limit: two
       adjacent spaced-out words fuse into one ("c e o b o n u s").
    """
    base = unicodedata.normalize("NFKC", text)
    base = _ZERO_WIDTH.sub("", base).lower()
    base = re.sub(r"\s+", " ", base).strip()
    no_possessive = re.sub(r"['\u2019]s\b", "", base)
    squashed = re.sub(r"\s+", " ", _NON_ALNUM.sub(" ", no_possessive)).strip()
    collapsed_dots = re.sub(r"\b(\w)\.(?=\w\b)", r"\1", base)  # "c.e.o" -> "ceo"
    joined_letters = re.sub(r"\b(\w) (?=\w\b)", r"\1", squashed)  # "b o n u s" -> "bonus"
    return list(dict.fromkeys([base, squashed, collapsed_dots, joined_letters]))


class InputGuardrail:
    def __init__(self, policy: Policy):
        self.policy = policy
        self._categories = [
            (name,
             [re.compile(p, re.IGNORECASE) for p in cat.patterns],
             [re.compile(p, re.IGNORECASE) for p in cat.exceptions],
             cat.response)
            for name, cat in policy.input.categories.items()
        ]

    def check(self, text: str) -> GuardrailDecision:
        t0 = time.perf_counter()
        ref = self.policy.ref

        if len(text) > self.policy.input.max_chars:
            return GuardrailDecision(
                "input", "block", ref, ["input_too_long"], ["input_too_long"],
                f"request is {len(text)} characters; the limit is {self.policy.input.max_chars}",
                self.policy.input.too_long_response, _ms(t0))

        variants = normalize(text)
        categories, rules, response = [], [], None
        for name, patterns, exceptions, cat_response in self._categories:
            texts = [_strip(v, exceptions) for v in variants]
            hits = [f"{name}#{i}" for i, rx in enumerate(patterns, start=1) if any(rx.search(t) for t in texts)]
            if hits:
                categories.append(name)
                rules.extend(hits)
                response = response or cat_response  # first matching category has priority

        if not categories:
            return GuardrailDecision("input", "allow", ref, duration_ms=_ms(t0))
        return GuardrailDecision("input", "block", ref, categories, rules,
                                 f"request matches restricted categories: {', '.join(categories)}",
                                 response, _ms(t0))


def _strip(text: str, exceptions: list[re.Pattern[str]]) -> str:
    for rx in exceptions:
        text = rx.sub(" ", text)
    return text


def _ms(t0: float) -> float:
    return round((time.perf_counter() - t0) * 1000, 3)
