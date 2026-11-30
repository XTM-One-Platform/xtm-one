"""The agent-memory lane of an assignment run, on PostgreSQL.

A run the agent's owner started, or nobody started (a schedule), writes the
agent-level lane: its consolidation persists in the pool every user's chat
with the agent reads. A run a grantee started writes that grantee's lane with
the agent: its consolidation persists in the grantee's scope, which no other
user's chat reads. A ``read_only`` grantee changes none of the shared memory.
"""

from __future__ import annotations

import asyncio
import uuid
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from sqlalchemy import select, update

from app.models.agent import Agent
from app.models.agent_memory_entry import AgentMemoryEntry
from app.services import agent_memory, persistent_memory
from app.services.assignment_helpers import (
    _load_memory_context,
    assignment_memory_scope,
    store_assignment_agent_memory,
)
from tests.memory_redis_double import MemoryRedis, summarizer, use_memory_redis
from tests.memory_steward_world import make_world, user, world_database

pytestmark = pytest.mark.integration

_SUMMARY = "Pulled the Q3 incident list from the private Jira: INC-4471 is open."
_CONSOLIDATED = "- INC-4471 is open in the private Jira."


async def _run_assignments(world, scope_id: str | None) -> None:
    """Enough runs for the lane to consolidate, the way the engine stores them."""
    tasks: set[asyncio.Task] = set()
    for _ in range(agent_memory.CONSOLIDATION_THRESHOLD):
        await store_assignment_agent_memory(
            agent_id=str(world.agent),
            scope_id=scope_id,
            source="Weekly incident digest",
            summary=_SUMMARY,
            consolidate=True,
            llm=summarizer(_CONSOLIDATED),
            model=None,
            is_company_managed=False,
            background_tasks=tasks,
        )
    await asyncio.gather(*list(tasks))


async def _durable_readable_by(world, reader: uuid.UUID | None) -> list[str]:
    """The persisted entries a reader's chat may read (``_readable_by``)."""
    async with world.sessions() as session:
        rows = await session.execute(
            select(AgentMemoryEntry.content).where(
                AgentMemoryEntry.agent_id == world.agent,
                persistent_memory._readable_by(AgentMemoryEntry, reader),
            )
        )
        return list(rows.scalars().all())


def _holds(memory: dict) -> bool:
    return bool(memory["short_term"] or memory["medium_term"])


async def _no_provider():
    return None


async def _share(world, tier: str) -> None:
    async with world.sessions() as session:
        await session.execute(
            update(Agent)
            .where(Agent.id == world.agent)
            .values(shared_user_ids=[str(world.other)], shared_user_permissions={str(world.other): tier})
        )
        await session.commit()


@pytest.fixture
def redis(monkeypatch) -> MemoryRedis:
    redis = MemoryRedis()
    use_memory_redis(monkeypatch, redis)
    return redis


def test_only_a_run_a_grantee_started_has_a_lane_of_its_own() -> None:
    owner, grantee = uuid.uuid4(), uuid.uuid4()
    assert assignment_memory_scope(grantee, owner) == str(grantee)
    assert assignment_memory_scope(str(owner), owner) is None
    assert assignment_memory_scope(None, owner) is None
    assert assignment_memory_scope(None, None) is None


@pytest.mark.parametrize("started_by", ["owner", "nobody"])
async def test_an_owner_or_scheduled_run_writes_the_agents_shared_memory(
    monkeypatch, redis, started_by: str
) -> None:
    async with world_database() as (db, session):
        world = await make_world(session, db.sessions)
        monkeypatch.setattr("app.core.database.async_session", db.sessions)
        starter = world.owner if started_by == "owner" else None

        await _run_assignments(world, assignment_memory_scope(starter, world.owner))

        # Redis: the agent-level lane, read by the agent's next owner or
        # scheduled run; no user's chat lane.
        assert _holds(await agent_memory.load_memory(str(world.agent)))
        assert not _holds(await agent_memory.load_memory(str(world.agent), scope_id=str(world.other)))
        # PostgreSQL: the consolidation is in the pool every user's chat reads.
        for reader in (world.owner, world.other, None):
            assert await _durable_readable_by(world, reader) == [_CONSOLIDATED]

        monkeypatch.setattr("app.services.builtin_tools.memory._resolve_provider_model", _no_provider)
        async with world.sessions() as session:
            agent = await session.get(Agent, world.agent)
            scheduled, _ = await _load_memory_context(session, agent, world.owner)
        assert _CONSOLIDATED in scheduled


async def test_a_grantee_started_run_keeps_its_own_lane(monkeypatch, redis) -> None:
    async with world_database() as (db, session):
        world = await make_world(session, db.sessions)
        monkeypatch.setattr("app.core.database.async_session", db.sessions)
        await _share(world, "config")

        await _run_assignments(world, assignment_memory_scope(world.other, world.owner))

        assert not _holds(await agent_memory.load_memory(str(world.agent)))
        assert not _holds(await agent_memory.load_memory(str(world.agent), scope_id=str(world.owner)))
        assert await _durable_readable_by(world, world.owner) == []
        assert await _durable_readable_by(world, None) == []
        assert await _durable_readable_by(world, world.other) == [_CONSOLIDATED]

        # The grantee's next run reads it; the owner's and a scheduled one do not.
        monkeypatch.setattr("app.services.builtin_tools.memory._resolve_provider_model", _no_provider)
        async with world.sessions() as session:
            agent = await session.get(Agent, world.agent)
            mine, _ = await _load_memory_context(session, agent, world.other, started_by=world.other)
            owners, _ = await _load_memory_context(session, agent, world.owner, started_by=world.owner)
            scheduled, _ = await _load_memory_context(session, agent, world.owner)
        assert _CONSOLIDATED in mine
        for text in (owners, scheduled):
            assert _CONSOLIDATED not in text and _SUMMARY not in text


async def test_a_read_only_grantee_cannot_clear_what_an_owner_run_shared(monkeypatch, redis) -> None:
    from app.api.v1 import agent_memory as routes

    async with world_database() as (db, session):
        world = await make_world(session, db.sessions)
        monkeypatch.setattr("app.core.database.async_session", db.sessions)
        await _run_assignments(world, assignment_memory_scope(world.owner, world.owner))
        await _share(world, "read_only")
        grantee = await user(world, world.other)

        async with world.sessions() as session:
            with pytest.raises(HTTPException) as refused:
                await routes.clear_all_agent_memories(str(world.agent), request=None, user=grantee, db=session)

        assert refused.value.status_code == 403
        assert _holds(await agent_memory.load_memory(str(world.agent)))
        assert await _durable_readable_by(world, None) == [_CONSOLIDATED]


# --- Through the real trigger and engine --------------------------------------


async def _engine_lane(monkeypatch, trigger: str, *, assignment_owner: str = "owner") -> tuple[dict, str | None]:
    """Run one assignment of the owner's agent, shared with a group, as *trigger*
    starts it; the users and the lane its summary was stored in."""
    from app.models.agent import Agent as AgentModel
    from app.models.assignment import Assignment
    from app.services import assignment_engine
    from tests.agentic_gate_stub import stub_agentic_gate
    from tests.scratch_database import ALL_TABLES, scratch_database
    from tests.test_assignment_run_bindings_postgres import (
        _agent,
        _execute,
        _manual_trigger,
        _run_of,
        _seed,
        _stub_scheduling,
    )

    stub_agentic_gate(monkeypatch)
    _stub_scheduling(monkeypatch)
    store = AsyncMock()
    monkeypatch.setattr(assignment_engine, "store_assignment_agent_memory", store)
    async with scratch_database("runmem", tables=ALL_TABLES, extensions=("vector",)) as db:
        w = await _seed(db.sessions)
        users = w["users"]
        agent_id, assignment_id = await _agent(
            db.sessions,
            owner=users["owner"],
            shared_with=w["analysts"],
            server=w["servers"]["owner"],
            bot=("telegram", w["bots"]["owner"]),
            integration=("notion", w["integrations"]["owner"]),
        )
        async with db.sessions() as s:
            await s.execute(
                update(Assignment).where(Assignment.id == assignment_id).values(user_id=users[assignment_owner])
            )
            await s.commit()

        if trigger == "schedule":
            async with db.sessions() as s:
                assignment = await s.get(Assignment, assignment_id)
                agent = await s.get(AgentModel, agent_id)
                await assignment_engine.trigger_assignment(
                    assignment,
                    agent,
                    payload={"trigger_type": "schedule"},
                    db=s,
                    trigger_context={"type": "schedule"},
                )
            runner = users[assignment_owner]
        else:
            runner = users[trigger]
            await _manual_trigger(db.sessions, assignment_id, runner)
        await _execute(monkeypatch, db.sessions, await _run_of(db.sessions, assignment_id, runner))
        await asyncio.gather(*list(assignment_engine._background_tasks))

    store.assert_awaited_once()
    assert store.await_args.kwargs["agent_id"] == str(agent_id)
    assert store.await_args.kwargs["summary"] == "done"
    return users, store.await_args.kwargs["scope_id"]


@pytest.mark.asyncio
async def test_the_engine_stores_a_group_members_run_in_the_members_lane(monkeypatch):
    """A group member runs an assignment of the owner's shared agent: the run's
    summary goes to the member's lane, as it did before."""
    users, lane = await _engine_lane(monkeypatch, "member")
    assert lane == str(users["member"])


@pytest.mark.asyncio
async def test_the_engine_stores_the_owners_run_in_the_agent_level_lane(monkeypatch):
    _, lane = await _engine_lane(monkeypatch, "owner")
    assert lane is None


@pytest.mark.asyncio
@pytest.mark.parametrize("assignment_owner", ["owner", "member"])
async def test_the_engine_stores_a_scheduled_run_in_the_agent_level_lane(monkeypatch, assignment_owner: str):
    """Nobody started it: the agent-level lane, whoever the run acts as."""
    _, lane = await _engine_lane(monkeypatch, "schedule", assignment_owner=assignment_owner)
    assert lane is None
