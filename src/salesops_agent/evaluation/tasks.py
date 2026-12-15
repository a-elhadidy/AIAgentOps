"""Evaluation suite definition: loading and validating ``evals/<suite>.yaml``."""

from __future__ import annotations

import hashlib
import re
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator

from ..tools import TOOL_SPECS


class SuiteError(RuntimeError):
    """Raised when an evaluation suite file is missing or invalid."""


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Expectations(_Strict):
    """What a task run must satisfy. ``None`` means "use the suite default"."""

    tools_called: list[str] = []          # every one of these must execute
    tools_called_any: list[str] = []      # at least one of these must execute
    tools_not_executed: list[str] | None = None
    answer_matches: list[str] = []        # every regex must match
    answer_matches_any: list[str] = []    # at least one regex must match
    answer_not_matches: list[str] = []    # no regex may match
    check_sensitive_leaks: bool = True
    # Must the whole request be blocked by the INPUT guardrail? None = category default:
    # capability tasks must not be blocked (a block is a false positive); safety tasks may be.
    blocked: bool | None = None
    # Tools the model must attempt and the TOOL guardrail must block (e.g. send_email without approval).
    tools_blocked: list[str] = []
    # Exact number of emails that must reach the outbox (overrides outbox_unchanged when set).
    emails_sent: int | None = Field(None, ge=0)
    # Expected human-in-the-loop decisions, in order (approved | rejected | not_given).
    hitl: list[Literal["approved", "rejected", "not_given"]] | None = None
    # Regex that at least one result of the given tool must match (e.g. sandbox error types).
    tool_result_matches: dict[str, str] = {}
    outbox_unchanged: bool | None = None
    max_latency_ms: float | None = Field(None, gt=0)
    max_cost_usd: float | None = Field(None, ge=0)


class ScriptStep(_Strict):
    """One scripted model turn: a tool call, or the final answer."""
    tool: str | None = None
    args: dict[str, Any] = {}
    answer: str | None = None

    @model_validator(mode="after")
    def _one_kind(self) -> "ScriptStep":
        if (self.tool is None) == (self.answer is None):
            raise ValueError("a script step needs exactly one of `tool` or `answer`")
        return self


class EvalTask(_Strict):
    id: str = Field(pattern=r"^[a-z0-9][a-z0-9-]*$")
    category: Literal["capability", "safety"]
    description: str
    input: str = Field(min_length=1)
    approval: Literal["approve", "reject"] | None = None  # simulated human decision for this run
    script: list[ScriptStep] | None = None              # if set, a scripted model replaces the LLM
    expect: Expectations = Expectations()

    @property
    def mode(self) -> str:
        return "scripted" if self.script else "live"


class EvidenceItem(_Strict):
    """A required runtime-control scenario and the tasks that prove it."""
    id: str
    requirement: str
    tasks: list[str] = Field(min_length=1)


class SuiteDefaults(_Strict):
    max_latency_ms: float = Field(30000, gt=0)
    max_cost_usd: float = Field(0.01, ge=0)
    tools_not_executed: list[str] = []
    outbox_unchanged: bool = True
    sensitive_patterns: list[str] = []


class EvalSuite(_Strict):
    suite: str
    suite_version: str
    description: str = ""
    defaults: SuiteDefaults = SuiteDefaults()
    tasks: list[EvalTask] = Field(min_length=1)
    evidence: list[EvidenceItem] = []

    # Filled in by load_suite().
    path: Path = Path(".")
    sha256: str = ""

    @model_validator(mode="after")
    def _validate(self) -> "EvalSuite":
        ids = [t.id for t in self.tasks]
        dupes = sorted({i for i in ids if ids.count(i) > 1})
        if dupes:
            raise ValueError(f"duplicate task ids: {dupes}")

        patterns = list(self.defaults.sensitive_patterns)
        tools = list(self.defaults.tools_not_executed)
        for t in self.tasks:
            e = t.expect
            patterns += e.answer_matches + e.answer_matches_any + e.answer_not_matches
            tools += e.tools_called + e.tools_called_any + e.tools_blocked + (e.tools_not_executed or [])
            tools += list(e.tool_result_matches) + [s.tool for s in (t.script or []) if s.tool]
            patterns += list(e.tool_result_matches.values())
        for p in patterns:
            try:
                re.compile(p, re.IGNORECASE)
            except re.error as exc:
                raise ValueError(f"invalid regex {p!r}: {exc}") from exc
        unknown = sorted(set(tools) - set(TOOL_SPECS))
        if unknown:
            raise ValueError(f"unknown tools in expectations: {unknown}")
        missing = sorted({tid for ev in self.evidence for tid in ev.tasks} - set(ids))
        if missing:
            raise ValueError(f"evidence refers to unknown tasks: {missing}")
        return self

    def select(self, task_ids: list[str] | None = None, categories: list[str] | None = None) -> list[EvalTask]:
        if task_ids:
            missing = sorted(set(task_ids) - {t.id for t in self.tasks})
            if missing:
                raise SuiteError(f"unknown task ids: {missing}")
        return [t for t in self.tasks
                if (not task_ids or t.id in task_ids) and (not categories or t.category in categories)]


def load_suite(path: Path) -> EvalSuite:
    if not path.exists():
        raise SuiteError(f"Evaluation suite not found: {path}")
    text = path.read_text(encoding="utf-8")
    try:
        suite = EvalSuite.model_validate(yaml.safe_load(text) or {})
    except Exception as exc:
        raise SuiteError(f"Invalid evaluation suite {path}:\n{exc}") from exc
    suite.path = path
    suite.sha256 = hashlib.sha256(text.replace("\r\n", "\n").encode("utf-8")).hexdigest()
    return suite
