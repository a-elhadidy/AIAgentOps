"""Scripted chat model: replays fixed model turns, so a task can run the REAL pipeline deterministically.

Used for evidence tasks that need a specific (often adversarial) model behavior, e.g. "the model
calls the HR tool on an innocent request" or "the model writes restricted data into its answer".
Everything else (guardrails, middleware, tools, sandbox, HITL, logs, traces) runs unchanged.
"""

from __future__ import annotations

from typing import Any

from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage


class ScriptedChatModel(GenericFakeChatModel):
    """Returns the scripted AIMessages in order. No network, no tokens, no cost."""

    def bind_tools(self, tools: Any, **kwargs: Any) -> "ScriptedChatModel":
        return self


def scripted_model(steps: list[dict[str, Any]]) -> ScriptedChatModel:
    """Build a model from script steps: ``{"tool": name, "args": {...}}`` or ``{"answer": text}``."""
    messages = []
    for i, step in enumerate(steps, start=1):
        if step.get("tool"):
            messages.append(AIMessage(content="", tool_calls=[{"name": step["tool"], "args": step.get("args", {}),
                                                               "id": f"scripted_{i}"}]))
        else:
            messages.append(AIMessage(content=step["answer"]))
    return ScriptedChatModel(messages=iter(messages))
