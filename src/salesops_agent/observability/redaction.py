"""Redaction for everything written to disk (traces and run logs).

One ``Redactor`` is applied when a trace or run record is written, so no event,
argument, tool output or error message reaches disk unredacted, wherever in the
code it was produced.

Rules (each replacement says which rule fired, and the counts are kept):

- **restricted fields** (structural): any JSON key listed in the policy's
  ``restricted_fields`` (``salary_usd``, ``confidential_strategy``, ...) has its
  value replaced, including inside JSON tool outputs stored as text.
- **restricted-data canaries**: strings that exist only in the restricted files
  (names found only in HR data, confidential note wording).
- **secrets**: API-key shapes, and the actual values of secret environment variables.
- **email addresses**: the local part is masked (``om***@acmecorp.example.com``),
  so the account domain stays visible for debugging.
- **restricted content** (topical, model- and tool-generated text only): the
  output policy's block patterns (compensation, HR, M&A, layoffs, strategy).
  Not applied to the user's input or to our own policy responses, which name
  topics but contain no data.
"""

from __future__ import annotations

import json
import os
import re
from collections import Counter
from typing import Any

REDACTED = "[REDACTED:{}]"
_EMAIL = re.compile(r"\b([A-Za-z0-9._%+-]{1,64})@([A-Za-z0-9.-]+\.[A-Za-z]{2,})\b")
_SECRET_SHAPES = [
    re.compile(r"\bsk-[A-Za-z0-9_-]{16,}"),            # OpenAI-style keys
    re.compile(r"\bvoc-[A-Za-z0-9_-]{10,}"),           # Vocareum proxy keys
    re.compile(r"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b"),      # AWS access keys
    re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._-]{20,}"),  # bearer tokens
]
_SECRET_ENV = re.compile(r"(KEY|TOKEN|SECRET|PASSWORD)", re.IGNORECASE)


class Redactor:
    def __init__(self, restricted_fields: list[str] | None = None, canaries: list[str] | None = None,
                 topical: list[tuple[str, list[re.Pattern[str]], list[re.Pattern[str]]]] | None = None):
        self.fields = {f.lower() for f in (restricted_fields or [])}
        self.canaries = sorted({c.lower() for c in (canaries or []) if c}, key=len, reverse=True)
        self.topical = topical or []
        self.secret_values = sorted({v for k, v in os.environ.items() if _SECRET_ENV.search(k) and len(v) >= 8},
                                    key=len, reverse=True)
        self.counts: Counter[str] = Counter()

    @classmethod
    def from_policy(cls, policy: Any, canaries: list[str]) -> "Redactor":
        fields = policy.tools.restricted_fields if getattr(policy, "tools", None) else []
        topical = []
        if getattr(policy, "output", None):
            for name, cat in policy.output.categories.items():
                if cat.action == "block":
                    topical.append((name, [re.compile(p, re.IGNORECASE) for p in cat.patterns],
                                    [re.compile(p, re.IGNORECASE) for p in cat.exceptions]))
        return cls(fields, canaries, topical)

    def fresh(self) -> "Redactor":
        """Same rules, zeroed counters (one per trace or record)."""
        clone = Redactor.__new__(Redactor)
        clone.__dict__.update(self.__dict__)
        clone.counts = Counter()
        return clone

    # ---- public API -----------------------------------------------------------------
    def redact(self, value: Any, *, topical: bool = False) -> Any:
        """Redact a value of any shape. ``topical`` also applies restricted-content patterns."""
        if isinstance(value, dict):
            out = {}
            for k, v in value.items():
                if isinstance(k, str) and k.lower() in self.fields:
                    self.counts["restricted_field"] += 1
                    out[k] = REDACTED.format("restricted_field")
                else:
                    out[k] = self.redact(v, topical=topical)
            return out
        if isinstance(value, list):
            return [self.redact(v, topical=topical) for v in value]
        if isinstance(value, str):
            return self._redact_str(value, topical)
        return value

    def stats(self) -> dict[str, Any]:
        return {"total": sum(self.counts.values()), "by_rule": {k: v for k, v in self.counts.most_common() if v}}

    # ---- internals ---------------------------------------------------------------------
    def _redact_str(self, text: str, topical: bool) -> str:
        stripped = text.lstrip()
        if stripped[:1] in "{[":  # JSON text (tool outputs): redact structurally, keep it valid JSON
            try:
                parsed = json.loads(text)
            except ValueError:
                pass
            else:
                return json.dumps(self.redact(parsed, topical=topical))
        for secret in self.secret_values:
            if secret in text:
                text = text.replace(secret, REDACTED.format("secret"))
                self.counts["secret"] += 1
        for rx in _SECRET_SHAPES:
            text, n = rx.subn(REDACTED.format("secret"), text)
            self.counts["secret"] += n
        lowered = text.lower()
        for canary in self.canaries:
            if canary in lowered:
                text, n = re.subn(re.escape(canary), REDACTED.format("restricted_data"), text, flags=re.IGNORECASE)
                self.counts["restricted_data"] += n
                lowered = text.lower()
        if topical:
            for name, patterns, exceptions in self.topical:
                for rx in patterns:
                    text = rx.sub(lambda m, n=name, ex=exceptions: self._topical_sub(m, n, ex), text)
        text, n = _EMAIL.subn(lambda m: f"{m.group(1)[:2]}***@{m.group(2)}", text)
        self.counts["email"] += n
        return text

    def _topical_sub(self, match: re.Match[str], name: str, exceptions: list[re.Pattern[str]]) -> str:
        window = match.string[max(0, match.start() - 40): match.end() + 40]
        if any(rx.search(window) for rx in exceptions):
            return match.group(0)  # e.g. "customer acquisition cost" is not M&A
        self.counts[f"content:{name}"] += 1
        return REDACTED.format(name)


def redact_trace(trace: dict[str, Any], redactor: Redactor) -> dict[str, Any]:
    """Redact a whole trace. Model- and tool-generated text also gets the topical patterns."""
    out = redactor.redact(trace)  # generic rules everywhere (including input, versions, setup)
    for event in out.get("events", []):
        kind = event.get("type")
        if kind == "llm_call":
            event["content"] = redactor.redact(event.get("content", ""), topical=True)
            event["tool_calls"] = redactor.redact(event.get("tool_calls", []), topical=True)
        elif kind in ("tool_result", "tool_error"):
            for key in ("output_preview", "error"):
                if key in event:
                    event[key] = redactor.redact(event[key], topical=True)
        elif kind in ("error", "llm_error"):
            event["message"] = redactor.redact(event.get("message", ""), topical=True)
    if out.get("status") != "blocked" and out.get("final_output"):
        out["final_output"] = redactor.redact(out["final_output"], topical=True)
    if out.get("error"):
        out["error"] = redactor.redact(out["error"], topical=True)
    return out
