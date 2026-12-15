"""Agent construction and invocation.

``build_agent`` assembles the agent from versioned parts (config, prompt,
toolset) instead of notebook globals. ``run_agent`` executes one request and
always produces a run log line and a trace file, whether the run succeeds or
fails.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from typing import Any

from langchain.agents import create_agent
from langchain.chat_models import init_chat_model
from langchain_core.messages import AIMessage, BaseMessage, ToolMessage

from . import __version__
from .config import Settings, require_credentials
from .data import CRMRepository
from .observability import RunTrace, append_run_log, estimate_cost_usd, new_run_id
from .observability.logging import get_logger
from .prompts import Prompt, load_prompt
from .schemas import SCHEMA_VERSION, RunRecord
from .tools import TOOL_SPECS, TOOLSET_VERSION, build_tools

log = get_logger("agent")

TOOL_OUTPUT_PREVIEW_CHARS = 2000


@dataclass
class AgentRuntime:
    settings: Settings
    prompt: Prompt
    repo: CRMRepository
    tool_names: list[str]
    agent: Any  # compiled LangGraph agent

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
            "tools": {name: TOOL_SPECS[name].version for name in self.tool_names},
            "model": self.settings.agent.model,
            "temperature": self.settings.agent.temperature,
        }


@dataclass
class AgentResult:
    run_id: str
    status: str  # "success" | "failed"
    answer: str | None
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    input_tokens: int = 0
    output_tokens: int = 0
    estimated_cost_usd: float | None = None
    latency_ms: float = 0.0
    failure_reason: str | None = None
    trace_path: str | None = None


def build_agent(settings: Settings, repo: CRMRepository | None = None) -> AgentRuntime:
    require_credentials(settings)
    prompt = load_prompt(settings.prompts_dir, settings.prompt.name, settings.prompt.version)
    repo = repo or CRMRepository.from_settings(settings)
    tools = build_tools(repo, settings)

    cfg = settings.agent
    model = init_chat_model(
        cfg.model,
        temperature=cfg.temperature,
        timeout=cfg.request_timeout_s,
        max_retries=cfg.max_retries,
    )
    agent = create_agent(model=model, tools=tools, system_prompt=prompt.render())
    log.info("agent_built", extra={"versions": {"prompt": prompt.ref, "toolset": TOOLSET_VERSION, "model": cfg.model}})
    return AgentRuntime(settings=settings, prompt=prompt, repo=repo, tool_names=[t.name for t in tools], agent=agent)


def run_agent(runtime: AgentRuntime, question: str, *, task_id: str | None = None) -> AgentResult:
    """Run one request end to end, writing ``logs/runs.jsonl`` and ``traces/<run_id>.json``."""
    settings = runtime.settings
    run_id = new_run_id()
    trace = RunTrace(run_id=run_id, input=question, versions=runtime.versions)
    trace.add_event("run_started", task_id=task_id, tools_available=runtime.tool_names)
    result = AgentResult(run_id=run_id, status="failed", answer=None)
    t0 = time.perf_counter()

    try:
        response = runtime.agent.invoke(
            {"messages": [{"role": "user", "content": question}]},
            config={"recursion_limit": settings.agent.recursion_limit, "metadata": {"run_id": run_id}},
        )
        messages: list[BaseMessage] = response["messages"]
        _record_messages(trace, result, messages)
        result.answer = _final_answer(messages)
        result.status = "success"
    except Exception as exc:  # recorded, never swallowed silently
        result.failure_reason = f"{type(exc).__name__}: {exc}"
        trace.add_event("error", error_type=type(exc).__name__, message=str(exc))
        log.exception("run_failed", extra={"run_id": run_id})

    result.latency_ms = round((time.perf_counter() - t0) * 1000, 1)
    result.estimated_cost_usd = estimate_cost_usd(settings, result.input_tokens, result.output_tokens)

    trace.usage = {"input_tokens": result.input_tokens, "output_tokens": result.output_tokens}
    trace.estimated_cost_usd = result.estimated_cost_usd
    trace.finish(result.status, final_output=result.answer, error=result.failure_reason)
    result.trace_path = str(trace.write(settings.traces_dir))

    record = RunRecord(
        run_id=run_id,
        timestamp=trace.started_at,
        task_id=task_id,
        user_input=question,
        status=result.status,
        tools_called=[c["name"] for c in result.tool_calls],
        latency_ms=result.latency_ms,
        input_tokens=result.input_tokens,
        output_tokens=result.output_tokens,
        estimated_cost_usd=result.estimated_cost_usd,
        failure_reason=result.failure_reason,
        versions=runtime.versions,
        trace_path=result.trace_path,
    )
    append_run_log(settings.logs_dir, record.model_dump(mode="json"))
    log.info("run_finished", extra={"run_id": run_id, "status": result.status, "latency_ms": result.latency_ms})
    return result


def _record_messages(trace: RunTrace, result: AgentResult, messages: list[BaseMessage]) -> None:
    """Turn the agent's message history into trace events, tool calls and token totals.

    These events are reconstructed after the run, so they carry order but no timing.
    """
    for msg in messages:
        if isinstance(msg, AIMessage):
            usage = msg.usage_metadata or {}
            result.input_tokens += usage.get("input_tokens", 0)
            result.output_tokens += usage.get("output_tokens", 0)
            for call in msg.tool_calls:
                result.tool_calls.append({"id": call["id"], "name": call["name"], "args": call["args"]})
                trace.add_event("tool_call", timed=False, tool=call["name"], args=call["args"], tool_call_id=call["id"])
            if msg.content or not msg.tool_calls:
                trace.add_event("llm_message", timed=False, content=_text(msg.content), usage=usage)
        elif isinstance(msg, ToolMessage):
            output = _text(msg.content)
            trace.add_event(
                "tool_result",
                timed=False,
                tool=msg.name,
                tool_call_id=msg.tool_call_id,
                status=getattr(msg, "status", "success"),
                output_preview=output[:TOOL_OUTPUT_PREVIEW_CHARS],
                output_chars=len(output),
            )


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
