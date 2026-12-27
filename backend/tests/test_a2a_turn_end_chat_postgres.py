"""An agent turn with no conversation that hands work to a partner, through ``run_agent_chat`` (#6786).

The model is a stub that calls the delegation tool the turn built, then ends as the case says.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from app.a2a.client import delegation
from app.llm.base import ChatResponse
from app.models.a2a import OUTCOME_CANCELLED
from app.models.agent import Agent
from app.models.user import User
from app.services import integration_tools
from app.tools.base import ToolCall
from tests.a2a_turn_end_world import OWN_RUNS, TASK, collect, partner_answers, partner_world, rows, run, status
from tests.test_prompt_guard_chat_surfaces_postgres import _FakeRedis
from tests.test_prompt_guard_session_postgres import _agent, _stub_turn

pytestmark = pytest.mark.integration


@pytest.fixture
async def world(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[SimpleNamespace]:
    async with partner_world(monkeypatch) as made:
        yield made


async def _turn(monkeypatch, world: SimpleNamespace, run_id, *, during=None, raises=None) -> None:
    """Run one turn: it sends the work, *during* happens, then it answers or *raises*."""
    from app.services.agent_chat import run_agent_chat

    built: dict[str, Any] = {}

    async def _tools(db, _bindings, *, context, **_kwargs):
        executor = integration_tools._SafeIntegrationExecutor()
        built["tools"] = await integration_tools._build_a2a_delegation_tool(
            db, "oauth_a2a", str(world.integration.id), executor, context
        )
        built["executor"] = executor
        return built["tools"], executor

    async def _loop(**_kwargs):
        name = built["tools"][0].name
        sent = await built["executor"].execute_tool(ToolCall(id="c", name=name, arguments={"message": "analyse this"}))
        assert "still_running" in str(sent.content), sent.content
        if during is not None:
            await during()
        if raises is not None:
            raise raises
        return ChatResponse(content="Done for now.", model="agent-model", stop_reason="end_turn", usage={})

    _stub_turn(monkeypatch)
    for target, value in {
        "app.core.redis.redis_client": AsyncMock(return_value=_FakeRedis()),
        "app.services.integration_tools.build_integration_tools": _tools,
        "app.services.agent_chat.run_agent_loop": _loop,
        "app.services.agent_chat.enforce_agentic_quota_ex": AsyncMock(return_value=(None, True)),
    }.items():
        monkeypatch.setattr(target, value)
    async with world.sessions() as session:
        template = _agent(await session.get(User, world.user))
        agent = await session.get(Agent, world.agent)
        for column in (c.key for c in Agent.__table__.columns):
            if column not in ("id", "name", "slug") and template.__dict__.get(column) is not None:
                setattr(agent, column, getattr(template, column))
        agent.integration_bindings = {"oauth_a2a": [str(world.integration.id)]}
        await session.commit()
        await run_agent_chat(
            session,
            str(world.user),
            agent,
            [],
            "Have the partner look at it.",
            parent_run_id=str(run_id) if run_id else None,
            meter_quota=False,
            prebuilt_llm=(SimpleNamespace(provider_name="fake"), "agent-model"),
        )
        await session.commit()


@pytest.mark.parametrize("trigger", [None, *OWN_RUNS])
async def test_the_answer_of_a_turn_that_ended_is_announced_and_collected(monkeypatch, world, trigger):
    run_id = await run(world, trigger) if trigger else None
    await _turn(monkeypatch, world, run_id)
    if run_id:
        await status(world, run_id, "completed")
    await partner_answers(world)

    assert [event["partner_task_id"] for event in world.published] == [TASK]
    collected = await collect(world)
    assert collected.succeeded, collected.detail


@pytest.mark.parametrize("trigger", [None, "sub_agent"])
async def test_an_answer_the_turn_did_not_read_is_announced_when_it_ends(monkeypatch, world, trigger):
    run_id = await run(world, trigger) if trigger else None

    async def _answers() -> None:
        await partner_answers(world)
        assert world.published == []

    await _turn(monkeypatch, world, run_id, during=_answers)
    assert len(world.published) == 1


async def test_a_turn_that_timed_out_cancels_its_partner_task(monkeypatch, world):
    await _turn(monkeypatch, world, None, raises=TimeoutError())
    await delegation.drain_background_a2a()
    [row] = await rows(world)
    assert row.outcome == OUTCOME_CANCELLED
    assert world.published == []
