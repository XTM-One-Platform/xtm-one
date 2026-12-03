"""A transfer answers in the output contract of the turn it takes over.

A flow's agent node wires a Structured output: the schema replaces the
agent's own format for the node's run (``session_output_schema``). When that
agent transfers the conversation, the target's answer IS the node's answer,
so the target runs under the same schema, whatever its own format: its system
prompt asks for the schema and its answer is delivered as bare JSON, which the
node publishes as ``fields``.

These drive the real ``run_agent_chat`` of both agents; only the model loop is
scripted.
"""

from __future__ import annotations

import contextlib
import json
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import app.services.agent_chat as agent_chat_mod
from app.llm.base import ChatResponse
from app.tools.base import ToolCall
from tests.test_agent_chat_evaluation import _caller_trace
from tests.test_agent_chat_smoke import _FakeRedis
from tests.test_handover_consult_chain import _IDENTITY, _ChainDB, _desk, _wire

_USER = str(uuid.uuid4())
_CONVERSATION = str(uuid.uuid4())
_SCHEMA = {
    "type": "object",
    "required": ["statut"],
    "properties": {"statut": {"type": "string", "enum": ["OK", "A_CORRIGER"]}},
}
#: The target's answer as a model in Markdown mode writes it: fenced.
_FENCED = '```json\n{"statut": "OK"}\n```'


class _DB(_ChainDB):
    """The chain's session, read under ``no_autoflush`` by the JSON contract's cancel check."""

    no_autoflush = contextlib.nullcontext()


async def _transferring_turn(**run_kwargs) -> dict:
    """The Analyst transfers to the Controller, which answers ``_FENCED``."""
    analyst = _desk("Analyst")
    controller = _desk("Controller")
    analyst.output_format = controller.output_format = "markdown"
    _wire(analyst, transfer=[controller])
    agents = [analyst, controller]
    turns: dict[str, dict] = {}
    rows: list = []
    real_run_agent_chat = agent_chat_mod.run_agent_chat

    async def _spy(*args, **kwargs):
        agent = args[2] if len(args) > 2 else kwargs["agent"]
        turns.setdefault(agent.name, {})["kwargs"] = kwargs
        return await real_run_agent_chat(*args, **kwargs)

    async def _loop(**kwargs):
        system = [m.content for m in kwargs["messages"] if m.role == "system"]
        name = next(match.group(1) for text in system if (match := _IDENTITY.search(text)))
        turns.setdefault(name, {})["system"] = "\n".join(system)
        if name == "Analyst":
            call = ToolCall(
                id="a-0",
                name="transfer_to_agent",
                arguments={"agent_id": str(controller.id), "reason": "The controller decides."},
            )
            await kwargs["executor"].execute_tool(call)
            return ChatResponse(content="Handing over.", model="fake-model", stop_reason="end_turn")
        return ChatResponse(content=_FENCED, model="fake-model", stop_reason="end_turn")

    with (
        patch("app.services.quota.check_agentic_quota", new=AsyncMock()),
        patch("app.services.quota.increment_agentic_usage", new=AsyncMock()),
        patch("app.core.redis.redis_client", new=AsyncMock(return_value=_FakeRedis())),
        patch("app.services.langfuse_tracing.trace_llm_call", new=AsyncMock(side_effect=lambda *a, **k: _caller_trace())),
        patch("app.services.langfuse_tracing.end_trace", new=MagicMock()),
        patch("app.llm.router.get_llm_for_user", new=AsyncMock(return_value=(SimpleNamespace(provider_name="fake"), "fake-model"))),
        patch("app.core.database.async_session", new=lambda: _DB(agents, rows)),
        patch("app.services.prompt_guards.guard_chat_message", new=AsyncMock(return_value=None)),
        patch("app.services.prompt_guards.guard_model_output", new=AsyncMock(side_effect=lambda text, **_k: text)),
        patch.object(agent_chat_mod, "run_agent_loop", new=_loop),
        patch.object(agent_chat_mod, "run_agent_chat", new=_spy),
    ):
        text, transferred_to = await real_run_agent_chat(
            _DB(agents, rows),  # type: ignore[arg-type]
            _USER,
            analyst,  # type: ignore[arg-type]
            [],
            "Check this answer.",
            conversation_id=_CONVERSATION,
            allow_handover=True,
            **run_kwargs,
        )
    return {"text": text, "transferred_to": transferred_to, "turns": turns, "controller": controller}


@pytest.mark.asyncio
async def test_the_transfer_target_answers_in_the_flow_schema():
    result = await _transferring_turn(session_output_schema=_SCHEMA)

    assert result["transferred_to"] == str(result["controller"].id)
    controller = result["turns"]["Controller"]
    assert controller["kwargs"]["session_output_schema"] == _SCHEMA
    # Its prompt asks for the schema, not for its own Markdown.
    assert '"A_CORRIGER"' in controller["system"]
    # Its fenced answer is delivered bare: the node reads it as `fields`.
    assert json.loads(result["text"]) == {"statut": "OK"}


@pytest.mark.asyncio
async def test_without_a_flow_schema_the_target_keeps_its_own_format():
    result = await _transferring_turn()

    controller = result["turns"]["Controller"]
    assert controller["kwargs"].get("session_output_schema") is None
    assert '"A_CORRIGER"' not in controller["system"]
    assert result["text"].strip() == _FENCED
