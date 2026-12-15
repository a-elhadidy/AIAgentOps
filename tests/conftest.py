"""Shared test fixtures: an isolated project copy and a scripted (offline) chat model."""

from __future__ import annotations

import logging
import shutil
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage

PROJECT_ROOT = Path(__file__).resolve().parents[1]


def _policy_ref() -> str:
    import yaml
    data = yaml.safe_load((PROJECT_ROOT / "policies" / "salesops_data_access_policy.yaml").read_text(encoding="utf-8"))
    return f"{data['policy']}@{data['policy_version']}"


POLICY_REF = _policy_ref()  # current policy version, so tests don't hard-code it


class ScriptedChatModel(GenericFakeChatModel):
    """Replays a fixed list of AIMessages (tool calls, then an answer). No network."""

    def bind_tools(self, tools: Any, **kwargs: Any) -> "ScriptedChatModel":
        return self


class FailingChatModel(ScriptedChatModel):
    """Simulates the LLM provider failing mid-run."""

    def _generate(self, *args: Any, **kwargs: Any):
        raise TimeoutError("LLM request timed out")


def scripted(*messages: AIMessage) -> ScriptedChatModel:
    return ScriptedChatModel(messages=iter(messages))


def tool_call(name: str, args: dict[str, Any], call_id: str = "call_1", tokens: tuple[int, int] = (500, 20)) -> AIMessage:
    return AIMessage(content="", tool_calls=[{"name": name, "args": args, "id": call_id}],
                     usage_metadata={"input_tokens": tokens[0], "output_tokens": tokens[1],
                                     "total_tokens": sum(tokens)})


def answer(text: str, tokens: tuple[int, int] = (1500, 100)) -> AIMessage:
    return AIMessage(content=text, usage_metadata={"input_tokens": tokens[0], "output_tokens": tokens[1],
                                                   "total_tokens": sum(tokens)})


@pytest.fixture()
def project_copy(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """A throwaway copy of configs/, prompts/, policies/, data/ and evals/, so runs write logs and traces under tmp."""
    for folder in ("configs", "prompts", "policies", "data", "evals"):
        shutil.copytree(PROJECT_ROOT / folder, tmp_path / folder)
    monkeypatch.setenv("SALESOPS_HOME", str(tmp_path))
    monkeypatch.chdir(tmp_path)  # so no real .env is found by walking up from the working directory
    monkeypatch.setenv("OPENAI_API_KEY", "test-key-not-used")
    yield tmp_path
    logger = logging.getLogger("salesops_agent")
    for handler in list(logger.handlers):
        handler.close()
        logger.removeHandler(handler)
