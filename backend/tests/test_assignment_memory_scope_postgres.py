"""The agent-memory lane of an assignment run, on PostgreSQL.

A run acting as the agent's owner, or as no one, writes the agent-level lane:
its consolidation persists in the pool every user's chat with the agent
reads. A run acting as a grantee (their trigger, their flow, a schedule of
their assignment) writes that grantee's lane with the agent: its
consolidation persists in the grantee's scope, which no other user's chat
reads. A per-user fan-out run keeps its target's lane, the owner's included, and so
does a run continuing a run kept in a person's lane. A run acting as no one
writes no agent memory. A ``read_only`` grantee changes none of the shared
memory.
"""

from __future__ import annotations

import asyncio
import uuid
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from sqlalchemy import delete, select, update

from app.models.agent import Agent
from app.models.agent_memory_entry import AgentMemoryEntry
from app.services import agent_memory, persistent_memory
from app.services.assignment_helpers import (
    _load_memory_context,
    assignment_memory_scope,
    store_assignment_agent_memory,
)
from tests.memory_redis_double import MemoryRedis, summarizer, use_memory_redis
from tests.memory_steward_world import entry, make_world, user, world_database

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


def test_the_lane_follows_the_person_the_run_acts_as() -> None:
    owner, grantee = uuid.uuid4(), uuid.uuid4()
    assert assignment_memory_scope(grantee, owner) == str(grantee)
    assert assignment_memory_scope(str(owner), owner) is None
    assert assignment_memory_scope(None, owner) is None
    assert assignment_memory_scope(None, None) is None
    # A private run (a per-user fan-out run, a run continuing a person's
    # lane) keeps its person's lane, the owner's included.
    assert assignment_memory_scope(owner, owner, private=True) == str(owner)
    assert assignment_memory_scope(grantee, owner, private=True) == str(grantee)


def test_a_retried_grantee_run_keeps_the_grantees_lane() -> None:
    """A retry copies the failed run's ``user_id``, not who started it."""
    from app.services.assignment_engine import _run_memory_lane

    owner, grantee = uuid.uuid4(), uuid.uuid4()
    retry: Any = SimpleNamespace(user_id=grantee, triggered_by_user_id=None, trigger_context={})
    agent: Any = SimpleNamespace(user_id=owner)
    assignment: Any = SimpleNamespace(run_as_all_users=False, is_company_managed=False)
    assert _run_memory_lane(retry, agent, assignment) == str(grantee)
    # A retry keeps its trigger context: the retry of an owner's run that
    # continued a person's lane keeps the owner's lane.
    retry = SimpleNamespace(user_id=owner, triggered_by_user_id=None, trigger_context={"private_memory_lane": True})
    assert _run_memory_lane(retry, agent, assignment) == str(owner)


async def test_only_a_run_in_a_persons_lane_reads_their_user_memory(monkeypatch) -> None:
    """User memory holds the person's profile and their conversations' notes:
    a run that writes the agent-level lane does not read it."""
    seen: list[str] = []

    async def _load(user_id):
        seen.append(user_id)
        return {"profile": "private"}

    monkeypatch.setattr("app.services.user_memory.load_user_memory", _load)
    monkeypatch.setattr("app.services.user_memory.format_user_memory_for_prompt", lambda memory, agent_id: "PRIVATE")
    agent: Any = SimpleNamespace(
        id=uuid.uuid4(),
        name="Digest",
        memory_short_term_enabled=False,
        memory_medium_term_enabled=False,
        memory_persistent_enabled=False,
        memory_user_enabled=True,
    )
    person = uuid.uuid4()
    _, shared_lane = await _load_memory_context(None, agent, person, lane=None)  # type: ignore[arg-type]
    _, own_lane = await _load_memory_context(None, agent, person, lane=str(person))  # type: ignore[arg-type]
    assert (shared_lane, own_lane, seen) == ("", "PRIVATE", [str(person)])


async def test_what_counts_as_private_work() -> None:
    """A conversation always; a flow run when it is marked; nothing else here."""
    from app.models.flow_run import FlowRun
    from app.services.assignment_engine import PRIVATE_MEMORY_LANE_CONTEXT, carried_work_is_private

    marked, plain = uuid.uuid4(), uuid.uuid4()
    rows = {
        marked: SimpleNamespace(trigger_context={PRIVATE_MEMORY_LANE_CONTEXT: True}),
        plain: SimpleNamespace(trigger_context={"source": "schedule"}),
    }

    class _DB:
        async def get(self, model, key):
            return rows.get(key) if model is FlowRun else None

    db: Any = _DB()
    assert await carried_work_is_private(db, conversation_id=str(uuid.uuid4())) is True
    assert await carried_work_is_private(db, flow_run_id=str(marked)) is True
    assert await carried_work_is_private(db, flow_run_id=str(plain)) is False
    assert await carried_work_is_private(db, run_id=str(uuid.uuid4())) is False
    assert await carried_work_is_private(db) is False


async def test_a_run_handed_private_work_inherits_the_mark() -> None:
    """A sub-agent task's run takes its parent run's mark, so the task's own
    tools find it in turn."""
    from app.models.assignment import AssignmentRun
    from app.services.assignment_engine import PRIVATE_MEMORY_LANE_CONTEXT, inherited_private_lane_context

    marked, plain = uuid.uuid4(), uuid.uuid4()
    rows = {
        marked: SimpleNamespace(trigger_context={PRIVATE_MEMORY_LANE_CONTEXT: True}),
        plain: SimpleNamespace(trigger_context={"type": "chat_handover"}, agent_id=None, user_id=None),
    }

    class _DB:
        async def get(self, model, key):
            return rows.get(key) if model is AssignmentRun else None

    db: Any = _DB()
    assert await inherited_private_lane_context(db, str(marked)) == {PRIVATE_MEMORY_LANE_CONTEXT: True}
    assert await inherited_private_lane_context(db, str(plain)) == {}
    assert await inherited_private_lane_context(db, None) == {}


def test_every_run_a_chat_turn_creates_carries_the_turns_mark() -> None:
    """The runs a turn creates (its parent run, a consult or a transfer child)
    are what a nested turn's tools see: each takes the turn's mark, and a
    sub-agent task's run its parent's."""
    import ast
    import inspect

    from app.services import agent_chat, sub_agent

    def _runs(module) -> list[ast.Call]:
        tree = ast.parse(inspect.getsource(module))
        return [
            node
            for node in ast.walk(tree)
            if isinstance(node, ast.Call) and getattr(node.func, "id", None) == "AssignmentRun"
        ]

    chat_runs = _runs(agent_chat)
    assert len(chat_runs) == 3
    for call in chat_runs:
        (context,) = [kw.value for kw in call.keywords if kw.arg == "trigger_context"]
        assert "_private_lane_context()" in ast.unparse(context)
    (task_run,) = _runs(sub_agent)
    (context,) = [kw.value for kw in task_run.keywords if kw.arg == "trigger_context"]
    assert "inherited_private_lane_context" in ast.unparse(context)
    assert "carries_private_lane" in ast.unparse(context)
    # ``run_agent_once`` may have no parent run: it hands its caller's work on.
    from app.services.builtin_tools import agent_builder

    (run_once,) = [
        node
        for node in ast.walk(ast.parse(inspect.getsource(agent_builder)))
        if isinstance(node, ast.Call)
        and getattr(node.func, "id", None) == "create_sub_agent_task"
        and any(kw.arg == "own_run_trigger" for kw in node.keywords)
    ]
    assert any(kw.arg == "carries_private_lane" for kw in run_once.keywords)


async def test_a_work_item_carries_the_privacy_of_where_it_was_filed() -> None:
    from app.models.work_item import WorkItem
    from app.services.assignment_engine import work_item_carries_private_work

    chat, plain = uuid.uuid4(), uuid.uuid4()
    rows = {
        # Filed before the mark: where it was filed decides.
        chat: SimpleNamespace(
            carries_private_work=False, conversation_id=uuid.uuid4(), origin_run_id=None, origin_flow_run_id=None
        ),
        plain: SimpleNamespace(
            carries_private_work=False, conversation_id=None, origin_run_id=None, origin_flow_run_id=None
        ),
    }

    class _DB:
        async def get(self, model, key):
            return rows.get(key) if model is WorkItem else None

    db: Any = _DB()
    assert await work_item_carries_private_work(db, str(chat)) is True
    assert await work_item_carries_private_work(db, str(plain)) is False
    assert await work_item_carries_private_work(db, None) is False


async def test_a_work_item_private_work_writes_stays_marked() -> None:
    """The platform marks an item filed or updated from private work, for good:
    a shared item a private chat adds a note to is marked, and an item filed
    by a private run stays marked once that run is purged."""
    from app.models.assignment import AssignmentRun
    from app.models.work_item import WorkItem
    from app.services.assignment_engine import PRIVATE_MEMORY_LANE_CONTEXT, work_item_carries_private_work
    from app.services.work_item import WorkItemOrigin, complete_work_item, create_work_item, update_work_item
    from tests.test_work_item_workspace_scope_postgres import _PERSON, _make_user, _pointed_at_db, _temp_database

    async with _temp_database() as sessions:
        async with sessions() as s:
            alice = await _make_user(s, email="alice@example.com")
            agent = Agent(name="Digest", slug="digest", persona="", enabled=True, user_id=alice.id)
            s.add(agent)
            await s.flush()
            run = AssignmentRun(
                agent_id=agent.id,
                user_id=alice.id,
                status="completed",
                trigger_context={PRIVATE_MEMORY_LANE_CONTEXT: True},
            )
            s.add(run)
            await s.commit()
            alice_id, run_id = str(alice.id), run.id

        async with _pointed_at_db(sessions):
            shared = await create_work_item(user_id=alice_id, title="Shared", writer=_PERSON)
            by_run = await create_work_item(
                user_id=alice_id, title="From a run", writer=_PERSON, origin=WorkItemOrigin(run_id=run_id)
            )
            async with sessions() as s:
                assert await work_item_carries_private_work(s, shared["id"]) is False

            await update_work_item(
                shared["id"],
                user_id=alice_id,
                note="INC-4471 is still open.",
                writer=_PERSON,
                origin=WorkItemOrigin(conversation_id=uuid.uuid4()),
            )
            await update_work_item(shared["id"], user_id=alice_id, note="Checked again.", writer=_PERSON)
            completed = await create_work_item(user_id=alice_id, title="Completed in a chat", writer=_PERSON)
            await complete_work_item(
                completed["id"],
                user_id=alice_id,
                result="Closed: INC-4471 fixed.",
                writer=_PERSON,
                origin=WorkItemOrigin(conversation_id=uuid.uuid4()),
            )
            async with sessions() as s:
                await s.execute(delete(AssignmentRun).where(AssignmentRun.id == run_id))
                await s.commit()
            async with sessions() as s:
                for item in (shared, by_run, completed):
                    assert (await s.get(WorkItem, uuid.UUID(item["id"]))).carries_private_work is True
                    assert await work_item_carries_private_work(s, item["id"]) is True


async def test_an_event_about_private_work_is_marked() -> None:
    """A platform event naming a work item private work wrote, a run in a
    person's lane (``run.*``'s ``run_id``, ``background_task.*``'s
    ``parent_run_id``) or a background task a conversation started marks the
    run or flow run it starts; both deliveries take the mark."""
    import inspect

    from app.models.assignment import AssignmentRun
    from app.models.sub_agent_task import SubAgentTask
    from app.models.work_item import WorkItem
    from app.services import flow_triggers, platform_events
    from app.services.assignment_engine import PRIVATE_MEMORY_LANE_CONTEXT, event_private_lane_context

    marked, plain = uuid.uuid4(), uuid.uuid4()
    private_run, chat_task, run_task = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    rows = {
        WorkItem: {
            marked: SimpleNamespace(carries_private_work=True),
            plain: SimpleNamespace(
                carries_private_work=False, conversation_id=None, origin_run_id=None, origin_flow_run_id=None
            ),
        },
        AssignmentRun: {private_run: SimpleNamespace(trigger_context={PRIVATE_MEMORY_LANE_CONTEXT: True})},
        SubAgentTask: {
            chat_task: SimpleNamespace(conversation_id=uuid.uuid4(), metadata_json={}),
            run_task: SimpleNamespace(conversation_id=None, metadata_json={"assignment_run_id": str(private_run)}),
        },
    }

    class _DB:
        async def get(self, model, key):
            return rows.get(model, {}).get(key)

    db: Any = _DB()
    for payload in (
        {"run_id": str(private_run)},
        {"parent_run_id": str(private_run)},
        {"task_id": str(chat_task)},
        {"task_id": str(run_task)},
    ):
        assert await event_private_lane_context(db, payload) == {PRIVATE_MEMORY_LANE_CONTEXT: True}, payload
    assert await event_private_lane_context(db, {"task_id": str(uuid.uuid4())}) == {}
    assert await event_private_lane_context(db, {"work_item_id": str(marked)}) == {PRIVATE_MEMORY_LANE_CONTEXT: True}
    assert await event_private_lane_context(db, {"work_item_ids": [str(plain), str(marked)]}) == {
        PRIVATE_MEMORY_LANE_CONTEXT: True
    }
    assert await event_private_lane_context(db, {"work_item_id": str(plain)}) == {}
    assert await event_private_lane_context(db, {"run_id": str(uuid.uuid4())}) == {}
    assert "event_private_lane_context(db, payload)" in inspect.getsource(platform_events._deliver)
    assert "event_private_lane_context(db, payload)" in inspect.getsource(flow_triggers.dispatch_flow_platform_event)


def test_a_sub_flow_of_a_flow_started_from_private_work_is_marked_too() -> None:
    from app.services.assignment_engine import PRIVATE_MEMORY_LANE_CONTEXT
    from app.services.flow_runner import FlowWalker

    marked: Any = SimpleNamespace(run=SimpleNamespace(trigger_context={PRIVATE_MEMORY_LANE_CONTEXT: True}))
    plain: Any = SimpleNamespace(run=SimpleNamespace(trigger_context={"source": "schedule"}))
    assert FlowWalker._private_lane_child_context(marked) == {PRIVATE_MEMORY_LANE_CONTEXT: True}
    assert FlowWalker._private_lane_child_context(plain) == {}


async def test_an_owner_run_writes_the_agents_shared_memory(monkeypatch, redis) -> None:
    async with world_database() as (db, session):
        world = await make_world(session, db.sessions)
        monkeypatch.setattr("app.core.database.async_session", db.sessions)
        person = world.owner

        await _run_assignments(world, assignment_memory_scope(person, world.owner))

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
            owners, _ = await _load_memory_context(session, agent, world.owner, lane=None)
        assert _CONSOLIDATED in owners


async def test_a_run_acting_as_a_grantee_keeps_its_own_lane(monkeypatch, redis) -> None:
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

        # The grantee's next run reads it; the owner's does not.
        monkeypatch.setattr("app.services.builtin_tools.memory._resolve_provider_model", _no_provider)
        async with world.sessions() as session:
            agent = await session.get(Agent, world.agent)
            mine, _ = await _load_memory_context(session, agent, world.other, lane=str(world.other))
            owners, _ = await _load_memory_context(session, agent, world.owner, lane=None)
        assert _CONSOLIDATED in mine
        assert _CONSOLIDATED not in owners and _SUMMARY not in owners


async def test_a_run_reads_the_persistent_entries_its_lane_may_read(monkeypatch, redis) -> None:
    """A run writing the agent-level lane reads the shared pool alone: none of
    the owner's private entries reach what it consolidates for every user. A
    run in a person's lane reads that person's entries and the pool."""
    async with world_database() as (db, session):
        world = await make_world(session, db.sessions)
        monkeypatch.setattr("app.core.database.async_session", db.sessions)
        monkeypatch.setattr("app.services.builtin_tools.memory._resolve_provider_model", _no_provider)
        await entry(world, "The team ships on Thursdays.", user=None, days_old=1)
        await entry(world, "The owner's Jira token rotates on the 3rd.", user=world.owner, days_old=1)
        await entry(world, "The grantee covers the EMEA queue.", user=world.other, days_old=1)

        async with world.sessions() as session:
            agent = await session.get(Agent, world.agent)
            owner_run, _ = await _load_memory_context(
                session, agent, world.owner, lane=assignment_memory_scope(world.owner, world.owner)
            )
            grantee_run, _ = await _load_memory_context(
                session, agent, world.other, lane=assignment_memory_scope(world.other, world.owner)
            )

        assert "Thursdays" in owner_run
        assert "Jira token" not in owner_run and "EMEA" not in owner_run
        assert "Thursdays" in grantee_run and "EMEA" in grantee_run
        assert "Jira token" not in grantee_run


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


#: The triggers that carry an earlier run's work on (``_engine_runs``).
_CARRIED = ("chain", "followup", "delegation", "chat_delegation", "flow_delegation", "builder", "followup_toggled")


async def _engine_runs(
    monkeypatch,
    trigger: str,
    *,
    runner: str | None,
    assignment_owner: str = "owner",
    agent_owner: str = "owner",
    lending: str | None = None,
    lending_after_trigger: bool = False,
    persistent_memory: bool = False,
) -> tuple[dict, AsyncMock]:
    """Run one assignment of *agent_owner*'s agent, shared with a group, as *trigger*
    starts it for *runner*; the users and the spy on the agent-memory store.

    ``chain``, ``followup`` and ``delegation`` first run the assignment of a
    company agent on its schedule, set to `Run As` the member: every user can
    open that run, kept in the member's lane. They then carry its work on, the
    assignment back to running as its owner: as the assignment's own identity
    (a chain), or as *runner* (a follow-up, a ``delegate_to_assignment`` or
    agent-builder ``trigger_assignment`` call the run makes, or a
    ``delegate_to_assignment`` call made in *runner*'s conversation or in
    the agent node of a flow run started from private work).
    ``followup_toggled`` first runs the owner's run of a per-user fan-out, then
    turns the fan-out off and follows that run up as *runner*. *lending* makes
    the agent lend less than the run uses: ``withheld`` withholds its integration,
    ``per_user`` makes that integration per user, ``template`` adds a per-user
    binding, ``assignment_binding`` binds the assignment to another of the
    owner's integrations, which the agent does not bind, ``foreign_share``
    binds the agent to a third person's integration shared with the owner
    alone, ``per_user_mcp`` makes its MCP server carry each person's own
    account. *lending_after_trigger* makes that change once the run is
    created, before it executes. ``flow_private``
    starts the assignment from a flow run started from private work,
    ``flow_agent_node`` from a flow run that ran an agent node first. ``inbox``
    dispatches a work item filed from a conversation to the assignment.
    *persistent_memory* turns the agent's persistent memory on."""
    from app.models.assignment import Assignment, AssignmentRun
    from app.models.integration import Integration
    from app.models.mcp_server import MCPServer
    from app.services import assignment_engine
    from app.services.flow_runner import FlowWalker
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
    if runner is None:
        monkeypatch.setattr(assignment_engine, "is_health_agent", lambda agent: True)
    fanout = trigger in ("fanout", "followup_toggled")
    continued = trigger in _CARRIED
    async with scratch_database("runmem", tables=ALL_TABLES, extensions=("vector",)) as db:
        w = await _seed(db.sessions)
        users = w["users"]
        agent_id, assignment_id = await _agent(
            db.sessions,
            owner=users[agent_owner],
            shared_with=None if fanout else w["analysts"],
            company=fanout or continued,
            server=w["servers"][agent_owner],
            bot=("telegram", w["bots"][agent_owner]),
            integration=({"owner": "notion", "admin": "github"}[agent_owner], w["integrations"][agent_owner]),
            **({"run_as_all_users": True} if fanout else {}),
        )
        async with db.sessions() as s:
            await s.execute(
                update(Assignment).where(Assignment.id == assignment_id).values(user_id=users[assignment_owner])
            )
            if persistent_memory:
                await s.execute(update(Agent).where(Agent.id == agent_id).values(memory_persistent_enabled=True))
            await s.commit()

        async def _lend_less() -> None:
            integration_id = w["integrations"][agent_owner]
            async with db.sessions() as s:
                if lending == "withheld":
                    await s.execute(
                        update(Agent)
                        .where(Agent.id == agent_id)
                        .values(integration_withholding={"integration_ids": [str(integration_id)]})
                    )
                elif lending == "per_user":
                    await s.execute(
                        update(Integration).where(Integration.id == integration_id).values(credential_mode="per_user")
                    )
                elif lending == "template":
                    await s.execute(
                        update(Agent).where(Agent.id == agent_id).values(integration_template_bindings=["opencti"])
                    )
                elif lending == "assignment_binding":
                    own = Integration(
                        provider="jira",
                        name="owner-jira",
                        auth_type="api_key",
                        status="connected",
                        user_id=users[agent_owner],
                        is_company_managed=False,
                    )
                    s.add(own)
                    await s.flush()
                    await s.execute(
                        update(Assignment)
                        .where(Assignment.id == assignment_id)
                        .values(integration_bindings={"jira": [str(own.id)]})
                    )
                elif lending == "foreign_share":
                    foreign = w["integrations"]["admin"]
                    await s.execute(
                        update(Integration)
                        .where(Integration.id == foreign)
                        .values(shared_user_ids=[str(users[agent_owner])])
                    )
                    await s.execute(
                        update(Agent)
                        .where(Agent.id == agent_id)
                        .values(integration_bindings={"notion": [integration_id], "github": [foreign]})
                    )
                elif lending == "per_user_mcp":
                    await s.execute(
                        update(MCPServer)
                        .where(MCPServer.id == uuid.UUID(w["servers"][agent_owner]))
                        .values(auth_mode="oauth", credential_mode="per_user")
                    )
                await s.commit()

        if lending and not lending_after_trigger:
            await _lend_less()

        person = users[runner] if runner else None
        if trigger == "manual":
            await _manual_trigger(db.sessions, assignment_id, person)
        elif trigger == "inbox":
            from app.models.work_item import WorkItem
            from app.services.autonomous import _dispatch_inbox_item

            async with db.sessions() as s:
                # Filed from a conversation: the platform writes where.
                item = WorkItem(user_id=person, title="Check the Q3 list", conversation_id=uuid.uuid4())
                s.add(item)
                await s.commit()
                await _dispatch_inbox_item(
                    s,
                    await s.get(Assignment, assignment_id),
                    await s.get(Agent, agent_id),
                    {"id": str(item.id), "title": item.title},
                    owner_user_id=str(person),
                    writer=None,
                    cap=1,
                )
        elif trigger in ("flow", "flow_private", "flow_agent_node"):
            marked = {"private_memory_lane": True} if trigger == "flow_private" else {}
            async with db.sessions() as s:
                walker: Any = SimpleNamespace(
                    db=s,
                    _renderer=None,
                    run=SimpleNamespace(id=uuid.uuid4(), trigger_context=marked),
                    user=SimpleNamespace(id=person),
                )
                if trigger == "flow_agent_node":
                    # An agent node ran before: its turn read the person's lane.
                    await FlowWalker._mark_private_lane(walker)
                result = await FlowWalker._exec_trigger_assignment(
                    walker, {"id": "start-it"}, {"assignment_id": str(assignment_id)}
                )
            assert result.park is not None, result.error
        elif continued:
            source_user = users["owner"] if fanout else users["member"]
            async with db.sessions() as s:
                if not fanout:
                    await s.execute(
                        update(Assignment).where(Assignment.id == assignment_id).values(run_as_user_id=source_user)
                    )
                    await s.commit()
                await assignment_engine.trigger_assignment(
                    await s.get(Assignment, assignment_id),
                    await s.get(Agent, agent_id),
                    payload={"trigger_type": "schedule"},
                    db=s,
                    trigger_context={"type": "schedule_fanout" if fanout else "schedule"},
                    triggered_by_user_id=source_user if fanout else None,
                )
            source_run = await _run_of(db.sessions, assignment_id, source_user)
            await _execute(monkeypatch, db.sessions, source_run)
            await asyncio.gather(*list(assignment_engine._background_tasks))
            assert store.await_args.kwargs["scope_id"] == str(source_user)
            async with db.sessions() as s:
                await s.execute(
                    update(Assignment)
                    .where(Assignment.id == assignment_id)
                    .values(run_as_user_id=None, run_as_all_users=False)
                )
                await s.commit()
            if trigger in ("delegation", "chat_delegation", "flow_delegation"):
                from app.services.builtin_tools.work_items import _run_delegate_to_assignment

                monkeypatch.setattr("app.core.database.async_session", db.sessions)
                origin: dict[str, str] = {
                    "delegation": {"delegating_run_id": str(source_run)},
                    "chat_delegation": {"delegating_conversation_id": str(uuid.uuid4())},
                    "flow_delegation": {"delegating_flow_run_id": str(await _private_flow_run(db.sessions, person))},
                }[trigger]
                reply = await _run_delegate_to_assignment(
                    assignment_id=str(assignment_id),
                    task="Handle it.",
                    acting_user_id=str(person),
                    delegating_agent_id=str(agent_id),
                    **origin,
                )
                assert reply.startswith("Delegated to assignment"), reply
            elif trigger == "builder":
                from app.services.builtin_tools import build_agent_builder_tool

                async with db.sessions() as s:
                    _defs, builder = build_agent_builder_tool(s, str(person), run_id=str(source_run))
                    reply = await builder.handler("trigger_assignment")(assignment_id=str(assignment_id))
                    await s.commit()
                assert "Run ID" in reply, reply
            else:
                async with db.sessions() as s:
                    await assignment_engine.trigger_assignment(
                        await s.get(Assignment, assignment_id),
                        await s.get(Agent, agent_id),
                        payload={"trigger_type": trigger},
                        db=s,
                        trigger_context={"type": trigger},
                        triggered_by_user_id=None if trigger == "chain" else person,
                        continues_run=await s.get(AssignmentRun, source_run),
                    )
        else:
            context = {"schedule": {"type": "schedule"}, "fanout": {"type": "schedule_fanout"}}[trigger]
            async with db.sessions() as s:
                await assignment_engine.trigger_assignment(
                    await s.get(Assignment, assignment_id),
                    await s.get(Agent, agent_id),
                    payload={"trigger_type": context["type"]},
                    db=s,
                    trigger_context=context,
                    triggered_by_user_id=person if fanout else None,
                )
        if lending and lending_after_trigger:
            await _lend_less()
        async with db.sessions() as s:
            (last_run,) = (
                (
                    await s.execute(
                        select(AssignmentRun.id).where(
                            AssignmentRun.assignment_id == assignment_id,
                            AssignmentRun.user_id == person,
                            AssignmentRun.status != "completed",
                        )
                    )
                )
                .scalars()
                .all()
            )
        await _execute(monkeypatch, db.sessions, last_run)
        await asyncio.gather(*list(assignment_engine._background_tasks))

    for call in store.await_args_list:
        assert call.kwargs["agent_id"] == str(agent_id)
        assert call.kwargs["summary"] == "done"
    return users, store


async def _private_flow_run(sessions, user_id) -> uuid.UUID:
    """A flow run started from private work (the flow builder marks it)."""
    from app.models.flow import Flow
    from app.models.flow_run import FlowRun
    from app.services.assignment_engine import PRIVATE_MEMORY_LANE_CONTEXT

    async with sessions() as s:
        flow = Flow(id=uuid.uuid4(), user_id=user_id, name="Triage", graph={"nodes": [], "edges": []})
        s.add(flow)
        await s.flush()
        run = FlowRun(
            flow_id=flow.id,
            flow_version_number=1,
            graph={"nodes": [], "edges": []},
            user_id=user_id,
            status="running",
            trigger_type="manual",
            trigger_context={"source": "flow_builder_tool", PRIVATE_MEMORY_LANE_CONTEXT: True},
        )
        s.add(run)
        await s.commit()
        return run.id


async def _engine_lane(
    monkeypatch,
    trigger: str,
    *,
    runner: str,
    assignment_owner: str = "owner",
    agent_owner: str = "owner",
    lending: str | None = None,
    lending_after_trigger: bool = False,
) -> tuple[dict, str | None]:
    """The users and the lane the run's summary was stored in."""
    users, store = await _engine_runs(
        monkeypatch,
        trigger,
        runner=runner,
        assignment_owner=assignment_owner,
        agent_owner=agent_owner,
        lending=lending,
        lending_after_trigger=lending_after_trigger,
    )
    assert store.await_count == (2 if trigger in _CARRIED else 1)
    return users, store.await_args.kwargs["scope_id"]


@pytest.mark.asyncio
@pytest.mark.parametrize("trigger", ["manual", "flow"])
async def test_the_engine_stores_a_group_members_run_in_the_members_lane(monkeypatch, trigger: str):
    """A group member runs an assignment of the owner's shared agent, with
    `Run Now` or from a flow they run: the run's summary goes to the member's
    lane, as it did before."""
    users, lane = await _engine_lane(monkeypatch, trigger, runner="member")
    assert lane == str(users["member"])


@pytest.mark.asyncio
@pytest.mark.parametrize("trigger", ["manual", "schedule"])
async def test_the_engine_stores_the_owners_run_in_the_agent_level_lane(monkeypatch, trigger: str):
    _, lane = await _engine_lane(monkeypatch, trigger, runner="owner")
    assert lane is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "lending", ["withheld", "per_user", "template", "assignment_binding", "foreign_share", "per_user_mcp"]
)
@pytest.mark.parametrize("trigger", ["manual", "schedule"])
async def test_the_owners_run_keeps_the_owners_lane_when_the_agent_lends_less_than_it_binds(
    monkeypatch, trigger: str, lending: str
):
    """The owner withholds an integration from the people the agent is shared
    with, one is per user, the assignment binds one the agent does not, the
    agent binds one the owner holds through someone else's share, or its MCP
    server carries the owner's own account: the owner's run reads what they
    cannot reach."""
    users, lane = await _engine_lane(monkeypatch, trigger, runner="owner", lending=lending)
    assert lane == str(users["owner"])


@pytest.mark.asyncio
@pytest.mark.parametrize("lending", ["withheld", "per_user"])
async def test_the_owners_run_judges_lending_again_when_it_executes(monkeypatch, lending: str):
    """Created while the agent lent everything (a delayed run, a queued
    delivery), executed after the owner withheld an integration or made it per
    user: it keeps the owner's lane."""
    users, lane = await _engine_lane(
        monkeypatch, "schedule", runner="owner", lending=lending, lending_after_trigger=True
    )
    assert lane == str(users["owner"])


@pytest.mark.asyncio
async def test_the_owners_run_writes_the_lane_it_read_even_if_the_agent_lends_everything_again(monkeypatch):
    """The agent lends everything when the run is created, less when it reads
    its memory, everything again before it writes: the write keeps the
    owner's lane it read, never widening to the agent-level one."""
    from app.services import integration_credentials

    answers = iter([True, False])

    async def _lends(db, agent, assignment=None) -> bool:
        return next(answers, True)

    monkeypatch.setattr(integration_credentials, "run_uses_only_what_the_agent_lends", _lends)
    users, lane = await _engine_lane(monkeypatch, "schedule", runner="owner")
    assert lane == str(users["owner"])


async def test_a_member_reads_nothing_an_owners_run_keeps_in_the_owners_lane(monkeypatch, redis) -> None:
    """Rule 19, as the member the agent is shared with."""
    async with world_database() as (db, session):
        world = await make_world(session, db.sessions)
        monkeypatch.setattr("app.core.database.async_session", db.sessions)
        await _share(world, "config")

        await _run_assignments(world, assignment_memory_scope(world.owner, world.owner, private=True))

        assert await _durable_readable_by(world, world.other) == []
        assert not _holds(await agent_memory.load_memory(str(world.agent)))
        assert not _holds(await agent_memory.load_memory(str(world.agent), scope_id=str(world.other)))
        monkeypatch.setattr("app.services.builtin_tools.memory._resolve_provider_model", _no_provider)
        async with world.sessions() as session:
            agent = await session.get(Agent, world.agent)
            members, _ = await _load_memory_context(session, agent, world.other, lane=str(world.other))
        assert _CONSOLIDATED not in members and _SUMMARY not in members


@pytest.mark.asyncio
async def test_the_engine_stores_a_scheduled_run_of_a_members_assignment_in_the_members_lane(monkeypatch):
    """Nobody started it, and it acts as the member who owns the assignment."""
    users, lane = await _engine_lane(monkeypatch, "schedule", runner="member", assignment_owner="member")
    assert lane == str(users["member"])


@pytest.mark.asyncio
async def test_the_engine_keeps_the_owners_per_user_fanout_run_in_the_owners_lane(monkeypatch):
    users, lane = await _engine_lane(monkeypatch, "fanout", runner="owner")
    assert lane == str(users["owner"])


@pytest.mark.asyncio
@pytest.mark.parametrize("trigger", ["chain", "followup"])
async def test_the_engine_keeps_a_run_continuing_a_members_run_out_of_the_agent_level_lane(monkeypatch, trigger: str):
    """The owner's run carries the result of a run kept in a member's lane:
    it stays in the owner's own lane, not the shared one."""
    users, lane = await _engine_lane(monkeypatch, trigger, runner="owner")
    assert lane == str(users["owner"])


@pytest.mark.asyncio
async def test_the_engine_keeps_a_run_delegated_by_a_members_run_out_of_the_agent_level_lane(monkeypatch):
    """The admin owns the company agent; a run kept in a member's lane
    delegates, as the admin, to an assignment of it: the delegated run stays
    in the admin's own lane, not the shared one."""
    users, lane = await _engine_lane(
        monkeypatch, "delegation", runner="admin", assignment_owner="admin", agent_owner="admin"
    )
    assert lane == str(users["admin"])


@pytest.mark.asyncio
@pytest.mark.parametrize("trigger", ["builder", "chat_delegation", "flow_delegation"])
async def test_the_engine_keeps_a_run_started_from_private_work_out_of_the_agent_level_lane(monkeypatch, trigger: str):
    """The admin owns the company agent and starts one of its assignments
    from a run kept in a member's lane (the agent builder's
    ``trigger_assignment``), from the admin's own conversation, or from the
    agent node of a flow run started from private work
    (``delegate_to_assignment``): the run stays in the admin's own lane."""
    users, lane = await _engine_lane(
        monkeypatch, trigger, runner="admin", assignment_owner="admin", agent_owner="admin"
    )
    assert lane == str(users["admin"])


@pytest.mark.asyncio
async def test_the_engine_keeps_a_run_from_a_flow_started_from_private_work_out_of_the_agent_level_lane(
    monkeypatch,
):
    """A flow run started from a run or conversation that reads a person's
    lane is marked; the owner's assignment it starts keeps the owner's lane."""
    users, lane = await _engine_lane(monkeypatch, "flow_private", runner="owner")
    assert lane == str(users["owner"])


@pytest.mark.asyncio
async def test_the_engine_keeps_a_run_from_a_flow_that_ran_an_agent_node_out_of_the_agent_level_lane(monkeypatch):
    """The owner's flow runs an agent node, whose turn reads the owner's
    lane, then starts the owner's assignment: that run keeps the owner's
    lane, even though the agent lends everything it binds."""
    users, lane = await _engine_lane(monkeypatch, "flow_agent_node", runner="owner")
    assert lane == str(users["owner"])


@pytest.mark.asyncio
async def test_the_engine_keeps_an_inbox_run_of_a_privately_filed_item_out_of_the_agent_level_lane(monkeypatch):
    """A work item filed from a conversation reaches the owner's inbox
    assignment: the run it starts stays in the owner's lane."""
    users, lane = await _engine_lane(monkeypatch, "inbox", runner="owner")
    assert lane == str(users["owner"])


@pytest.mark.asyncio
async def test_a_follow_up_keeps_the_lane_the_run_used_after_its_settings_change(monkeypatch):
    """The owner's per-user fan-out run used the owner's lane; the fan-out is
    turned off before the owner follows it up. The follow-up reads the lane
    the run recorded, not the one its settings would give now."""
    users, lane = await _engine_lane(monkeypatch, "followup_toggled", runner="owner")
    assert lane == str(users["owner"])


@pytest.mark.asyncio
async def test_the_engine_stores_no_agent_memory_for_a_run_acting_as_no_one(monkeypatch):
    """A Platform Health run nobody started."""
    _, store = await _engine_runs(monkeypatch, "schedule", runner=None)
    store.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("case", "lends"),
    [
        ("own", True),
        ("company", True),
        ("assignment_clears", True),
        ("restricted_company", False),
        ("trigger_integration", False),
        ("assignment_mcp_per_user", False),
        ("assignment_mcp_private", False),
        ("assignment_mcp_company", True),
    ],
)
async def test_what_an_owners_run_uses_decides_whether_it_reads_only_what_the_agent_lends(case: str, lends: bool):
    """Judged on what the run uses: the owner's own integration the agent
    binds, or a company-managed one, reaches every user of the agent; one
    restricted to a group does not, nor the integration an integration-event
    trigger reads that the agent does not lend, nor an MCP server of the
    assignment that carries each person's own account, nor the owner's own
    server the assignment adds and the agent does not bind (a company-managed
    one does reach them). An assignment that binds nothing uses none of the
    agent's bindings."""
    from app.models.integration import Integration
    from app.models.mcp_server import MCPServer
    from app.services.integration_credentials import run_uses_only_what_the_agent_lends
    from tests.scratch_database import ALL_TABLES, scratch_database
    from tests.test_assignment_run_bindings_postgres import _seed

    async with scratch_database("lends", tables=ALL_TABLES, extensions=("vector",)) as db:
        w = await _seed(db.sessions)
        async with db.sessions() as s:
            company = Integration(
                provider="jira",
                name="company-jira",
                auth_type="api_key",
                status="connected",
                user_id=w["users"]["admin"],
                is_company_managed=True,
            )
            per_user_server = MCPServer(
                name="per-user", user_id=w["users"]["owner"], auth_mode="oauth", credential_mode="per_user"
            )
            private_server = MCPServer(name="owner-other", user_id=w["users"]["owner"])
            company_server = MCPServer(name="company", user_id=w["users"]["admin"], is_company_managed=True)
            s.add_all([company, per_user_server, private_server, company_server])
            await s.commit()
            agent = SimpleNamespace(
                user_id=w["users"]["owner"],
                is_company_managed=False,
                integration_withholding=None,
                integration_template_bindings=None,
                integration_bindings={"notion": [w["integrations"]["owner"]]},
                mcp_server_ids=[w["servers"]["owner"]],
            )
            assignment = SimpleNamespace(
                integration_bindings=None, trigger_type="manual", trigger_config={}, tool_sources=None
            )
            if case == "company":
                agent.integration_bindings = {**agent.integration_bindings, "jira": [str(company.id)]}
            elif case == "assignment_clears":
                agent.integration_bindings = {"github": [w["integrations"]["admin"]]}
                assignment.integration_bindings = {}
            elif case == "restricted_company":
                agent.integration_bindings = {"confluence": [w["integrations"]["restricted"]]}
            elif case == "trigger_integration":
                assignment.trigger_type = "integration_event"
                assignment.trigger_config = {"provider": "github", "integration_id": w["integrations"]["admin"]}
            elif case == "assignment_mcp_per_user":
                assignment.tool_sources = [str(per_user_server.id)]
            elif case == "assignment_mcp_private":
                # The owner's own server, shared credential, the agent does not bind.
                assignment.tool_sources = [w["servers"]["owner"], str(private_server.id)]
            elif case == "assignment_mcp_company":
                assignment.tool_sources = [w["servers"]["owner"], str(company_server.id)]

            assert await run_uses_only_what_the_agent_lends(s, agent, assignment) is lends


@pytest.mark.asyncio
@pytest.mark.parametrize(("runner", "lane"), [("owner", ""), ("member", "member")])
async def test_a_runs_memory_tools_use_the_runs_lane(monkeypatch, runner: str, lane: str):
    """The owner's run on the agent-level lane searches and stores in the pool
    alone, never the owner's own entries; a member's run in the member's lane."""
    from app.services import builtin_tools

    built: list[tuple[str, str]] = []
    real_search, real_store = builtin_tools.build_memory_search_tool, builtin_tools.build_memory_store_tool

    def _search(agent_id: str, user_id: str):
        built.append(("search", user_id))
        return real_search(agent_id, user_id)

    def _store(agent_id: str, user_id: str, **kwargs):
        built.append(("store", user_id))
        return real_store(agent_id, user_id, **kwargs)

    monkeypatch.setattr(builtin_tools, "build_memory_search_tool", _search)
    monkeypatch.setattr(builtin_tools, "build_memory_store_tool", _store)
    users, _ = await _engine_runs(monkeypatch, "manual", runner=runner, persistent_memory=True)
    expected = str(users[lane]) if lane else ""
    assert built == [("search", expected), ("store", expected)]


@pytest.mark.asyncio
async def test_a_task_spawned_for_a_run_on_the_agent_level_lane_uses_no_memory() -> None:
    """A background task's turn acts as its parent run's person: spawned for
    a run on the agent-level lane, or for a task's run that carries the mark,
    it uses no memory, and so does a run with no user, which acts as its
    agent's owner; spawned for a run in a person's lane, or for a Platform
    Health run, which acts as no one (none to keep out), it keeps it."""
    from app.models.assignment import AssignmentRun
    from app.services.assignment_engine import (
        NO_MEMORY_CONTEXT,
        PRIVATE_MEMORY_LANE_CONTEXT,
        inherited_no_memory_context,
    )
    from app.services.health.identity import HEALTH_ROLES

    owner, member = uuid.uuid4(), uuid.uuid4()
    agent = SimpleNamespace(
        id=uuid.uuid4(),
        user_id=owner,
        is_company_managed=False,
        integration_withholding=None,
        integration_template_bindings=None,
        integration_bindings=None,
        mcp_server_ids=None,
    )

    health_agent = SimpleNamespace(
        **{**vars(agent), "id": uuid.uuid4(), "is_company_managed": True, "health_role": next(iter(HEALTH_ROLES))}
    )
    agents = {agent.id: agent, health_agent.id: health_agent}

    def _run(user_id, context=None, of=agent):
        return SimpleNamespace(
            id=uuid.uuid4(), agent_id=of.id, assignment_id=None, user_id=user_id, trigger_context=context
        )

    shared, personal = _run(owner), _run(member)
    marked = _run(member, {NO_MEMORY_CONTEXT: True})
    private = _run(owner, {PRIVATE_MEMORY_LANE_CONTEXT: True})
    ownerless, health = _run(None), _run(None, of=health_agent)
    rows = {r.id: r for r in (shared, personal, marked, private, ownerless, health)}

    class _DB:
        async def get(self, model, key):
            if model is AssignmentRun:
                return rows.get(key)
            return agents.get(key)

    db: Any = _DB()
    assert await inherited_no_memory_context(db, str(shared.id)) == {NO_MEMORY_CONTEXT: True}
    assert await inherited_no_memory_context(db, str(marked.id)) == {NO_MEMORY_CONTEXT: True}
    assert await inherited_no_memory_context(db, str(personal.id)) == {}
    assert await inherited_no_memory_context(db, str(private.id)) == {}
    assert await inherited_no_memory_context(db, str(ownerless.id)) == {NO_MEMORY_CONTEXT: True}
    assert await inherited_no_memory_context(db, str(health.id)) == {}
    assert await inherited_no_memory_context(db, None) == {}


def test_a_background_task_carries_its_no_memory_mark_to_its_turn() -> None:
    """The mark is written on the task and its own run when it is spawned,
    and its worker's turn reads it."""
    import ast
    import inspect
    import textwrap

    from app.services import sub_agent

    spawn = inspect.getsource(sub_agent)
    assert (
        "no_memory = {} if carries_private_lane else await inherited_no_memory_context(own_db, parent_run_id)" in spawn
    )
    assert spawn.count("**no_memory,") == 2
    worker = ast.parse(textwrap.dedent(inspect.getsource(sub_agent._execute_sub_agent_task)))
    calls = [
        node
        for node in ast.walk(worker)
        if isinstance(node, ast.Call) and getattr(node.func, "id", None) == "run_agent_chat"
    ]
    assert calls
    for call in calls:
        value = next(k.value for k in call.keywords if k.arg == "without_memory")
        assert isinstance(value, ast.Name) and value.id == "_without_memory"
