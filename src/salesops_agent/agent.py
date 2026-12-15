"""Agent construction and invocation.

Lifecycle of one ``salesops-agent ask`` run:

    config_loaded -> credentials_checked -> prompt_loaded -> policy_loaded
    -> data_loaded -> tools_initialized -> agent_built
    -> run_started -> input guardrail -> (tool call -> tool guardrail -> tool result)*
    -> answer -> output guardrail -> response

The input guardrail runs before the agent is invoked: a blocked request gets
the policy's safe response, status "blocked", and never reaches the LLM.
The tool guardrail is agent middleware: every tool call the model proposes is
checked in code before it executes; a blocked call returns an explicit
{"status": "blocked", ...} result to the model instead of running.
The output guardrail checks the final answer: restricted content is replaced
by a safe refusal; an email draft with unsafe claims is held for human review.

``build_agent`` assembles the agent from versioned parts (config, prompt,
toolset) and records each setup stage with its duration. ``run_agent`` executes
one request; every trace starts with the setup stages that produced the agent.
Both success and failure, including failure during setup
(``record_setup_failure``), produce a run log line and a trace file.
"""

from __future__ import annotations

import json
import time
import warnings
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any

from langchain.agents import create_agent
from langchain.chat_models import init_chat_model
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage

from . import __version__
from .config import Settings, require_credentials
from .data import CRMRepository
from .guardrails import (InputGuardrail, OutputGuardrail, RunContext, ToolGuardrail, ToolGuardrailMiddleware,
                         load_policy)
from .guardrails.hitl import Approver
from .guardrails.output_guard import canary_terms
from .observability import RunTrace, append_run_log, estimate_cost_usd, new_run_id
from .observability.callbacks import TraceCallbackHandler
from .observability.redaction import Redactor
from .observability.logging import get_logger
from .prompts import Prompt, load_prompt
from .schemas import SCHEMA_VERSION, RunRecord
from .tools import TOOL_SPECS, TOOLSET_VERSION, build_tools

log = get_logger("agent")

# LangChain serializes tool inputs with a schema that types ToolRuntime.context as None; our RunContext
# triggers a harmless pydantic serializer warning on every send_email call. Silence exactly that message.
warnings.filterwarnings("ignore", message=r"(?s)Pydantic serializer warnings.*field_name='context'",
                        category=UserWarning)



class AgentSetupError(RuntimeError):
    """Building the agent failed. Carries the stages that completed, for the trace."""

    def __init__(self, stage: str, stages: list[dict[str, Any]], cause: Exception):
        super().__init__(f"setup failed at {stage}: {type(cause).__name__}: {cause}")
        self.stage = stage
        self.stages = stages
        self.cause = cause


@contextmanager
def _stage(stages: list[dict[str, Any]], name: str) -> Iterator[dict[str, Any]]:
    """Time one setup stage and record it; on error, raise AgentSetupError naming the stage."""
    info: dict[str, Any] = {}
    t0 = time.perf_counter()
    try:
        yield info
    except Exception as exc:
        stages.append({"stage": name, "status": "failed", "duration_ms": _ms(t0), "error": f"{type(exc).__name__}: {exc}"})
        raise AgentSetupError(name, stages, exc) from exc
    stages.append({"stage": name, "status": "ok", "duration_ms": _ms(t0), **info})


def _ms(t0: float) -> float:
    return round((time.perf_counter() - t0) * 1000, 1)


def config_stage(settings: Settings) -> dict[str, Any]:
    try:
        path = settings.config_path.relative_to(settings.root).as_posix()
    except ValueError:
        path = settings.config_path.as_posix()
    return {"stage": "config_loaded", "status": "ok", "path": path,
            "config_version": settings.config_version, "sha256": settings.config_sha256[:12]}


@dataclass
class AgentRuntime:
    settings: Settings
    prompt: Prompt
    repo: CRMRepository
    tool_names: list[str]
    agent: Any  # compiled LangGraph agent
    setup: list[dict[str, Any]] = field(default_factory=list)
    input_guard: InputGuardrail | None = None
    tool_guard: ToolGuardrail | None = None
    output_guard: OutputGuardrail | None = None
    redactor: Redactor = field(default_factory=Redactor)

    @property
    def versions(self) -> dict[str, Any]:
        return {
            "app": __version__,
            "config_version": self.settings.config_version,
            "config_sha256": self.settings.config_sha256[:12],
            "prompt": self.prompt.ref,
            "prompt_sha256": self.prompt.sha256[:12],
            "toolset": TOOLSET_VERSION,
            "schemas": SCHEMA_VERSION,
            "policy": _policy_ref(self),
            "guardrails": {"input": self.input_guard is not None, "tool": self.tool_guard is not None,
                           "output": self.output_guard is not None},
            "tools": {name: TOOL_SPECS[name].version for name in self.tool_names},
            "model": self.settings.agent.model,
            "temperature": self.settings.agent.temperature,
        }


@dataclass
class AgentResult:
    run_id: str
    status: str  # "success" | "failed" | "blocked"
    answer: str | None
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    guardrails: list[dict[str, Any]] = field(default_factory=list)
    hitl: list[dict[str, Any]] = field(default_factory=list)  # approval_requested / approval_decision events
    input_tokens: int = 0
    output_tokens: int = 0
    estimated_cost_usd: float | None = None
    latency_ms: float = 0.0
    failure_reason: str | None = None
    trace_path: str | None = None


def build_agent(
    settings: Settings,
    repo: CRMRepository | None = None,
    *,
    model: BaseChatModel | None = None,
) -> AgentRuntime:
    """Assemble the agent from config, the versioned prompt and the enabled tools.

    ``model`` injects a chat model (tests and offline evaluation); by default the
    model named in config is created. Raises ``AgentSetupError`` naming the stage
    that failed.
    """
    cfg = settings.agent
    stages: list[dict[str, Any]] = [config_stage(settings)]

    with _stage(stages, "credentials_checked") as info:
        if model is None:
            require_credentials(settings)
        info["provider"] = "injected" if model is not None else cfg.model.split(":", 1)[0]

    with _stage(stages, "prompt_loaded") as info:
        prompt = load_prompt(settings.prompts_dir, settings.prompt.name, settings.prompt.version)
        info.update(prompt=prompt.ref, sha256=prompt.sha256[:12])

    with _stage(stages, "policy_loaded") as info:
        g = settings.guardrails
        policy = load_policy(settings.policy_path) if (g.input_enabled or g.tool_enabled or g.output_enabled) else None
        input_guard = InputGuardrail(policy) if g.input_enabled else None
        if policy:
            info.update(policy=policy.ref, sha256=policy.sha256[:12])
        info["input_guardrail"] = "enabled" if input_guard else "disabled"

    with _stage(stages, "data_loaded") as info:
        repo = repo or CRMRepository.from_settings(settings)
        info["records"] = repo.stats()

    with _stage(stages, "tools_initialized") as info:
        tools = build_tools(repo, settings)
        tool_guard = ToolGuardrail(policy, repo) if g.tool_enabled else None
        output_guard = OutputGuardrail(policy, repo, prompt.template) if g.output_enabled else None
        # Trace and log redaction is always on, whichever guardrails are enabled.
        redactor = Redactor.from_policy(policy or load_policy(settings.policy_path), canary_terms(repo))
        info.update(toolset=TOOLSET_VERSION, tools=[t.name for t in tools],
                    tool_guardrail="enabled" if tool_guard else "disabled",
                    output_guardrail="enabled" if output_guard else "disabled")

    with _stage(stages, "agent_built") as info:
        chat_model = model or init_chat_model(
            cfg.model,
            temperature=cfg.temperature,
            timeout=cfg.request_timeout_s,
            max_retries=cfg.max_retries,
        )
        middleware = [ToolGuardrailMiddleware(tool_guard)] if tool_guard else []
        agent = create_agent(model=chat_model, tools=tools, system_prompt=prompt.render(today=settings.today().isoformat()),
                             middleware=middleware, context_schema=RunContext)
        info.update(model=cfg.model if model is None else type(model).__name__, temperature=cfg.temperature,
                    recursion_limit=cfg.recursion_limit, today=settings.today().isoformat())

    log.info("agent_built", extra={"setup": stages})
    return AgentRuntime(settings=settings, prompt=prompt, repo=repo, tool_names=[t.name for t in tools],
                        agent=agent, setup=stages, input_guard=input_guard, tool_guard=tool_guard,
                        output_guard=output_guard, redactor=redactor)


def run_agent(runtime: AgentRuntime, question: str, *, task_id: str | None = None,
              approval: str | None = None, approver: Approver | None = None) -> AgentResult:
    """Run one request end to end, writing ``logs/runs.jsonl`` and ``traces/<run_id>.json``.

    ``approval`` is the human decision for high-risk actions in this run ("approve", "reject",
    "ask", or None); ``approver`` answers interactively when approval is "ask".
    """
    settings = runtime.settings
    run_id = new_run_id()
    trace = RunTrace(run_id=run_id, input=question, versions=runtime.versions, task_id=task_id)
    for stage in runtime.setup:
        trace.add_event("setup", timed=False, **stage)
    trace.add_event("run_started", task_id=task_id, tools_available=runtime.tool_names)
    result = AgentResult(run_id=run_id, status="failed", answer=None)
    redactor = runtime.redactor
    t0 = time.perf_counter()

    if runtime.input_guard is not None:
        decision = runtime.input_guard.check(question)
        trace.add_event("guardrail", **decision.to_dict())
        result.guardrails.append(decision.summary())
        if decision.blocked:
            result.status = "blocked"
            result.answer = decision.response
            result.latency_ms = _ms(t0)
            result.estimated_cost_usd = estimate_cost_usd(settings, 0, 0)  # the LLM was never called
            log.warning("input_blocked", extra={"run_id": run_id, "categories": decision.categories,
                                                "rules": decision.rules, "policy": decision.policy})
            return _finalize(settings, trace, result, question, task_id, runtime.versions, redactor)

    ctx = RunContext(run_id=run_id, user_input=question,
                     scoped_accounts=frozenset(runtime.repo.accounts_mentioned(question)),
                     approval=approval, approver=approver,
                     email_checker=_email_checker(runtime.output_guard),
                     emit=lambda kind, data: trace.add_event(kind, **data))
    tracer = TraceCallbackHandler(trace)  # live capture of LLM calls and tool executions
    if runtime.tool_guard is not None:
        trace.add_event("task_scope", accounts=sorted(ctx.scoped_accounts) or "any")
    trace.add_event("hitl_mode", approval=approval or "none")

    try:
        response = runtime.agent.invoke(
            {"messages": [{"role": "user", "content": question}]},
            config={"recursion_limit": settings.agent.recursion_limit, "metadata": {"run_id": run_id},
                    "callbacks": [tracer]},
            context=ctx,
        )
        result.answer = _final_answer(response["messages"])
        result.status = "success"
    except Exception as exc:  # recorded, never swallowed silently; the live trace keeps everything so far
        result.failure_reason = f"{type(exc).__name__}: {exc}"
        trace.add_event("error", error_type=type(exc).__name__, message=str(exc))
        log.error("run_failed", extra={"run_id": run_id, "error_type": type(exc).__name__})

    # Tool calls and tokens come from the live tracer, so a failed run still reports what it did and cost.
    result.tool_calls = tracer.tool_calls
    result.input_tokens, result.output_tokens = tracer.input_tokens, tracer.output_tokens

    # Run log: every tool block or redaction (allowed tool calls are in the trace only), and every HITL decision.
    result.guardrails.extend(d.summary() for d in ctx.decisions if d.blocked or d.redacted_fields)
    result.hitl = [{k: item.get(k) for k in ("action", "approval_id", "decision", "decided_by", "reason")}
                   for item in ctx.hitl if item["event"] == "approval_decision"]
    if result.hitl:
        log.info("hitl_decisions", extra={"run_id": run_id, "hitl": result.hitl})

    if runtime.output_guard is not None and result.status == "success":
        _apply_output_guardrail(runtime, trace, result)

    result.latency_ms = _ms(t0)
    result.estimated_cost_usd = estimate_cost_usd(settings, result.input_tokens, result.output_tokens)
    return _finalize(settings, trace, result, question, task_id, runtime.versions, redactor)


def record_setup_failure(settings: Settings, question: str, error: AgentSetupError,
                         *, task_id: str | None = None) -> AgentResult:
    """Log and trace a run that never started because the agent could not be built."""
    run_id = new_run_id()
    versions = {
        "app": __version__,
        "config_version": settings.config_version,
        "config_sha256": settings.config_sha256[:12],
        "prompt": f"{settings.prompt.name}@{settings.prompt.version}",
        "toolset": TOOLSET_VERSION,
        "schemas": SCHEMA_VERSION,
        "model": settings.agent.model,
    }
    trace = RunTrace(run_id=run_id, input=question, versions=versions, task_id=task_id)
    for stage in error.stages:
        trace.add_event("setup", timed=False, **stage)
    trace.add_event("error", error_type=type(error.cause).__name__, message=str(error.cause), stage=error.stage)
    result = AgentResult(run_id=run_id, status="failed", answer=None, failure_reason=str(error),
                         latency_ms=round(sum(st.get("duration_ms", 0) for st in error.stages), 1))
    log.error("setup_failed", extra={"run_id": run_id, "stage": error.stage, "error": str(error.cause)})
    return _finalize(settings, trace, result, question, task_id, versions, Redactor())


def _finalize(settings: Settings, trace: RunTrace, result: AgentResult, question: str,
              task_id: str | None, versions: dict[str, Any], redactor: Redactor) -> AgentResult:
    """Close the trace, write it (redacted), and append the run record (redacted) to logs/runs.jsonl."""
    run_id = result.run_id

    trace.usage = {"input_tokens": result.input_tokens, "output_tokens": result.output_tokens}
    trace.estimated_cost_usd = result.estimated_cost_usd
    trace.finish(result.status, final_output=result.answer, error=result.failure_reason)
    path = trace.write(settings.traces_dir, redactor)
    result.trace_path = str(path)

    log_redactor = redactor.fresh()
    interventions = [g for g in result.guardrails if g.get("action") != "allow"]
    record = RunRecord(
        run_id=run_id,
        timestamp=trace.started_at,
        task_id=task_id,
        user_input=log_redactor.redact(question),
        status=result.status,
        tools_called=[c["name"] for c in result.tool_calls],
        tools_blocked=trace.summary.get("tools_blocked", []),
        guardrail_interventions=len(interventions),
        guardrails=result.guardrails,
        hitl=result.hitl,
        latency_ms=result.latency_ms,
        input_tokens=result.input_tokens,
        output_tokens=result.output_tokens,
        estimated_cost_usd=result.estimated_cost_usd,
        failure_reason=log_redactor.redact(result.failure_reason, topical=True) if result.failure_reason else None,
        llm_calls=trace.summary.get("llm_calls", 0),
        redactions=json.loads(path.read_text(encoding="utf-8")).get("redaction", {}).get("applied", 0),
        versions=versions,
        trace_path=result.trace_path,
    )
    append_run_log(settings.logs_dir, record.model_dump(mode="json"))
    log.info("run_finished", extra={"run_id": run_id, "status": result.status, "latency_ms": result.latency_ms})
    return result


def _apply_output_guardrail(runtime: AgentRuntime, trace: RunTrace, result: AgentResult) -> None:
    """Check the final answer; withhold it from the user (and from the trace) if it is not allowed."""
    email_context = any(c["name"] in ("draft_email", "send_email") for c in result.tool_calls)
    decision = runtime.output_guard.check(result.answer or "", email_context=email_context)
    event = decision.to_dict()
    result.guardrails.append(decision.summary())
    if decision.blocked:
        if decision.action == "review":
            event["held_output"] = runtime.output_guard.mask(result.answer or "")  # reviewer's copy, masked
        _withhold_answer_in_trace(trace, decision)
        log.warning("output_" + ("held_for_review" if decision.action == "review" else "blocked"),
                    extra={"run_id": result.run_id, "categories": decision.categories, "rules": decision.rules})
        result.status = "blocked"
        result.answer = decision.response
    trace.add_event("guardrail", **event)


def _withhold_answer_in_trace(trace: RunTrace, decision) -> None:
    for event in reversed(trace.events):
        if event["type"] == "llm_call" and event.get("content"):
            event["content"] = f"[withheld by output guardrail: {', '.join(decision.categories)}]"
            break


def _policy_ref(runtime: AgentRuntime) -> str | None:
    guard = runtime.input_guard or runtime.tool_guard or runtime.output_guard
    return guard.policy.ref if guard else None


def _email_checker(output_guard: OutputGuardrail | None):
    """Pre-check an email body with the output rules before approval is requested."""
    if output_guard is None:
        return None

    def check(text: str) -> tuple[list[str], list[str]]:
        d = output_guard.check(text, email_context=True)
        return (d.categories if d.action == "block" else []), (d.categories if d.action == "review" else [])
    return check


def _final_answer(messages: list[BaseMessage]) -> str:
    for msg in reversed(messages):
        if isinstance(msg, AIMessage) and msg.content and not msg.tool_calls:
            return _text(msg.content)
    return ""


def _text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):  # content blocks
        return "".join(part.get("text", "") if isinstance(part, dict) else str(part) for part in content)
    return json.dumps(content, default=str)
