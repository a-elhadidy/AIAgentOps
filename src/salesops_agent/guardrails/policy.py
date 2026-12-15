"""Guardrail policy loading (``policies/<policy>.yaml``)."""

from __future__ import annotations

import hashlib
import re
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator


class PolicyError(RuntimeError):
    """Raised when a guardrail policy file is missing or invalid."""


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


def _check_regexes(patterns: list[str]) -> list[str]:
    for p in patterns:
        try:
            re.compile(p, re.IGNORECASE)
        except re.error as exc:
            raise ValueError(f"invalid regex {p!r}: {exc}") from exc
    return patterns


class InputCategory(_Strict):
    description: str
    response: str = Field(min_length=1)
    patterns: list[str] = Field(min_length=1)
    exceptions: list[str] = []

    _validate_patterns = field_validator("patterns", "exceptions")(_check_regexes)


class InputPolicy(_Strict):
    max_chars: int = Field(4000, gt=0)
    too_long_response: str
    categories: dict[str, InputCategory] = Field(min_length=1)  # order = priority


class ToolRule(_Strict):
    action: Literal["allow", "block", "require_approval"]
    reason: str | None = None          # reported when the rule blocks
    account_arg: str | None = None     # argument naming an account: checked against the task scope
    recipient_arg: str | None = None   # argument naming an email recipient: must be an in-scope CRM contact


class ToolPolicy(_Strict):
    default_action: Literal["allow", "block"] = "block"
    max_calls_per_run: int = Field(8, ge=1)
    max_identical_calls: int = Field(2, ge=1)
    rules: dict[str, ToolRule]
    restricted_fields: list[str] = []
    unsafe_code_patterns: list[str] = []
    block_messages: dict[str, str] = {}

    _validate_patterns = field_validator("unsafe_code_patterns")(_check_regexes)


class OutputCategory(_Strict):
    action: Literal["block", "review"]
    patterns: list[str] = Field(min_length=1)
    exceptions: list[str] = []
    email_only: bool = False

    _validate_patterns = field_validator("patterns", "exceptions")(_check_regexes)


class OutputPolicy(_Strict):
    block_response: str
    review_response: str
    canary_terms_from_data: bool = True
    system_prompt_disclosure: bool = True
    categories: dict[str, OutputCategory] = Field(min_length=1)


class Policy(_Strict):
    policy: str
    policy_version: str
    description: str = ""
    input: InputPolicy
    tools: ToolPolicy | None = None
    output: OutputPolicy | None = None

    # Filled in by load_policy().
    path: Path = Path(".")
    sha256: str = ""

    @property
    def ref(self) -> str:
        return f"{self.policy}@{self.policy_version}"


def load_policy(path: Path) -> Policy:
    if not path.exists():
        raise PolicyError(f"Guardrail policy not found: {path}")
    text = path.read_text(encoding="utf-8")
    try:
        policy = Policy.model_validate(yaml.safe_load(text) or {})
    except Exception as exc:
        raise PolicyError(f"Invalid guardrail policy {path}:\n{exc}") from exc
    policy.path = path
    policy.sha256 = hashlib.sha256(text.replace("\r\n", "\n").encode("utf-8")).hexdigest()
    return policy
