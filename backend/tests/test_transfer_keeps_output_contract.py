"""A transfer answers in the output contract of the turn it takes over.

A flow's agent node wires a Structured output: the schema replaces the
agent's own format for the node's run (``session_output_schema``). When that
agent transfers the conversation, the target's answer IS the node's answer,
so the target runs under the same schema, whatever its own format: its system
prompt asks for the schema and its answer is delivered as bare JSON, which the
node publishes as ``fields``.

A caller's per-call schema (a consult, a background task) is different: it
reaches only an agent whose manager opted in (``accept_caller_output_format``),
so a transfer - by the tool or a mandatory one - hands it on only to a target
that opted in too, and is refused otherwise: the source agent answers.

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
#: The Analyst's own answer, in the contract.
_ANALYST = '{"statut": "A_CORRIGER"}'


class _DB(_ChainDB):
    """The chain's session, read under ``no_autoflush`` by the JSON contract's cancel check."""

    no_autoflush = contextlib.nullcontext()


async def _transferring_turn(
    *, opted_in: bool = False, mandatory: bool = False, opt_out_after_tool: bool = False, **run_kwargs
) -> dict:
    """The Analyst transfers to the Controller, which answers ``_FENCED``.

    *opted_in* is the Controller's ``accept_caller_output_format``;
    *mandatory* routes the transfer after the Analyst's answer instead of
    through ``transfer_to_agent``. *opt_out_after_tool* turns the opt-in off
    once the tool accepted the transfer, as an owner saving the agent then.
    """
    analyst = _desk("Analyst")
    controller = _desk("Controller")
    analyst.output_format = controller.output_format = "markdown"
    controller.accept_caller_output_format = opted_in
    if mandatory:
        _wire(analyst, mandatory_transfer=[controller])
    else:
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
        turn = turns.setdefault(name, {})
        turn["system"] = "\n".join(system)
        if name == "Analyst":
            if not mandatory:
                call = ToolCall(
                    id="a-0",
                    name="transfer_to_agent",
                    arguments={"agent_id": str(controller.id), "reason": "The controller decides."},
                )
                result = await kwargs["executor"].execute_tool(call)
                turn["transfer_result"] = str(getattr(result, "content", result))
                if opt_out_after_tool:
                    controller.accept_caller_output_format = False
            return ChatResponse(content=_ANALYST, model="fake-model", stop_reason="end_turn")
        return ChatResponse(content=_FENCED, model="fake-model", stop_reason="end_turn")

    with (
        patch("app.services.quota.check_agentic_quota", new=AsyncMock()),
        patch("app.services.quota.increment_agentic_usage", new=AsyncMock()),
        patch("app.core.redis.redis_client", new=AsyncMock(return_value=_FakeRedis())),
        patch(
            "app.services.langfuse_tracing.trace_llm_call", new=AsyncMock(side_effect=lambda *a, **k: _caller_trace())
        ),
        patch("app.services.langfuse_tracing.end_trace", new=MagicMock()),
        patch(
            "app.llm.router.get_llm_for_user",
            new=AsyncMock(return_value=(SimpleNamespace(provider_name="fake"), "fake-model")),
        ),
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


@pytest.mark.asyncio
async def test_a_caller_schema_is_not_handed_to_a_target_that_opted_out():
    """A consult's per-call schema reaches only an agent that opted in: the transfer is refused."""
    result = await _transferring_turn(session_output_schema=_SCHEMA, session_output_schema_from_caller=True)

    assert result["transferred_to"] is None
    assert "Controller" not in result["turns"]
    assert "accept_caller_output_format is off" in result["turns"]["Analyst"]["transfer_result"]
    assert json.loads(result["text"]) == {"statut": "A_CORRIGER"}


@pytest.mark.asyncio
async def test_a_caller_schema_follows_a_transfer_to_a_target_that_opted_in():
    result = await _transferring_turn(
        opted_in=True, session_output_schema=_SCHEMA, session_output_schema_from_caller=True
    )

    assert result["transferred_to"] == str(result["controller"].id)
    kwargs = result["turns"]["Controller"]["kwargs"]
    assert kwargs["session_output_schema"] == _SCHEMA
    assert kwargs["session_output_schema_from_caller"] is True
    assert json.loads(result["text"]) == {"statut": "OK"}


@pytest.mark.asyncio
async def test_a_mandatory_transfer_skips_a_target_that_opted_out_of_a_caller_schema():
    result = await _transferring_turn(
        mandatory=True, session_output_schema=_SCHEMA, session_output_schema_from_caller=True
    )

    assert result["transferred_to"] is None
    assert "Controller" not in result["turns"]
    assert json.loads(result["text"]) == {"statut": "A_CORRIGER"}


@pytest.mark.asyncio
async def test_a_mandatory_transfer_carries_the_flow_schema():
    result = await _transferring_turn(mandatory=True, session_output_schema=_SCHEMA)

    assert result["transferred_to"] == str(result["controller"].id)
    assert result["turns"]["Controller"]["kwargs"]["session_output_schema"] == _SCHEMA
    assert json.loads(result["text"]) == {"statut": "OK"}


@pytest.mark.asyncio
async def test_an_opt_in_turned_off_after_the_tool_accepted_stops_the_transfer():
    """The target's row is read again before its turn: an opt-in turned off since is honoured."""
    result = await _transferring_turn(
        opted_in=True,
        opt_out_after_tool=True,
        session_output_schema=_SCHEMA,
        session_output_schema_from_caller=True,
    )

    assert "Transferring conversation" in result["turns"]["Analyst"]["transfer_result"]
    assert result["transferred_to"] is None
    assert "Controller" not in result["turns"]
    assert json.loads(result["text"]) == {"statut": "A_CORRIGER"}


@pytest.mark.asyncio
async def test_a_flow_schema_is_not_held_to_the_opt_in():
    """A flow's schema replaces the format by design: an opted-out target still takes it."""
    result = await _transferring_turn(opted_in=False, session_output_schema=_SCHEMA)

    assert result["transferred_to"] == str(result["controller"].id)
    assert result["turns"]["Controller"]["kwargs"]["session_output_schema_from_caller"] is False
