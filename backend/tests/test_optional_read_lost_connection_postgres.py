"""An optional read that loses its database connection costs its own data, never the turn (#7037).

Against a real PostgreSQL (``tests/scratch_database.py``) with the session's
backend terminated: every optional read made while a turn is prepared gives its
answer or its fallback and the next statement on the caller's session runs, a
chat turn still answers, the inbox pass goes on to the next inbox, and unsaved
work is never dropped silently.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import exc as sa_exc
from sqlalchemy import select, text

import app.models  # noqa: F401 - every table, for ALL_TABLES
from app.core.db_availability import read_again_if_lost, recover_session, session_needs_rollback
from app.llm.base import ChatResponse
from app.models.agent import Agent
from app.models.assignment import Assignment
from app.models.fleet import Fleet, FleetMember
from app.models.user import User
from app.models.work_item import WorkItem
from app.services import assignment_helpers, autonomous, fleet_autonomy, fleet_runs, work_item
from app.services.ctem.scoping import scope_gate_store as ctem_scope_gate_store
from app.services.fleet_source_holders import fleet_source_holders_block
from app.services.organization import injection, profile
from app.services.workspaces import create_workspace
from tests.scratch_database import ALL_TABLES, scratch_database
from tests.test_prompt_guard_session_postgres import _agent as _chat_agent
from tests.test_prompt_guard_session_postgres import _stub_turn

pytestmark = pytest.mark.integration


@asynccontextmanager
async def _database() -> AsyncIterator[Any]:
    async with scratch_database("lostconn", tables=ALL_TABLES, extensions=("vector",)) as db:
        yield db


async def _cut(db: Any, session: Any) -> None:
    """Terminate the backend *session* is on, in the middle of its transaction."""
    pid = (await session.execute(text("SELECT pg_backend_pid()"))).scalar_one()
    async with db.engine.connect() as other:
        assert (await other.execute(text("SELECT pg_terminate_backend(:pid, 5000)"), {"pid": pid})).scalar_one()


async def _lost(db: Any, session: Any) -> BaseException:
    """The error of a statement on *session* whose connection was cut."""
    await _cut(db, session)
    with pytest.raises(sa_exc.DBAPIError) as caught:
        await session.execute(text("SELECT 1"))
    return caught.value


def _user() -> User:
    return User(id=uuid.uuid4(), email=f"{uuid.uuid4().hex[:8]}@test.local", full_name="Alice", hashed_password="x")


async def _seed(session: Any) -> SimpleNamespace:
    """A fleet that holds its gates at tool level, its orchestrator, and the orchestrator's owner."""
    user = _user()
    session.add(user)
    await session.flush()
    agent = Agent(
        id=uuid.uuid4(),
        name="Lead",
        slug=f"lead-{uuid.uuid4().hex[:6]}",
        user_id=user.id,
        integration_bindings={"github": [str(uuid.uuid4())]},
        builtin_tool_ids=["inventory"],
        memory_persistent_enabled=True,
    )
    session.add(agent)
    await session.flush()
    workspace = await create_workspace(session, user_id=user.id, name="Home")
    fleet = Fleet(
        user_id=user.id,
        slug="desks",
        name="Desks",
        workspace_id=workspace.id,
        orchestrator_agent_id=agent.id,
        enforce_gates_at_tool_level=True,
    )
    session.add(fleet)
    await session.flush()
    session.add(FleetMember(fleet_id=fleet.id, agent_id=agent.id, role="member"))
    await session.commit()
    return SimpleNamespace(user=user, agent=agent, fleet_id=fleet.id)


async def _fleet_run_block(session: Any, world: SimpleNamespace) -> bool:
    """The block is still built: the read inside it that lost the connection is the one that recovers."""
    return "No organization profile is saved yet" in await profile.fleet_run_context(session, world.agent.id)


#: Every optional read of a turn's preparation, and what it answers when its connection is cut before it.
_READS: dict[str, tuple[Any, Any]] = {
    "fleet_instructions": (lambda s, w: fleet_autonomy.fleet_instructions_for_run(s, w.fleet_id), None),
    "fleet_sources": (lambda s, w: fleet_source_holders_block(s, w.agent, w.fleet_id), ""),
    "trace_metadata": (lambda s, w: fleet_runs.run_fleet_trace_metadata(s, w.agent.id), {}),
    "parent_run_agent": (lambda s, w: fleet_runs.parent_run_agent_id(s, uuid.uuid4()), None),
    "slot_preload": (lambda s, w: fleet_runs.member_slot_preload_groups(s, w.agent), []),
    "assignment_memory": (lambda s, w: assignment_helpers._load_memory_context(s, w.agent, w.user.id), ("", "")),
    "organization_summary": (lambda s, w: injection.organization_summary_for(s, agent=w.agent), ""),
    "organization_of_a_fleet_run": (_fleet_run_block, True),
    "ctem_fleet": (lambda s, w: profile.ctem_fleet(s, w.fleet_id), False),
}


@pytest.mark.parametrize("name", list(_READS))
@pytest.mark.parametrize("already_broken", [False, True], ids=["cut-before-it", "broken-by-an-earlier-read"])
async def test_an_optional_read_gives_its_fallback_and_the_session_goes_on(
    monkeypatch: pytest.MonkeyPatch, name: str, already_broken: bool
) -> None:
    monkeypatch.setattr("app.services.builtin_tools.memory._resolve_provider_model", AsyncMock(return_value=None))
    monkeypatch.setattr("app.services.user_memory.load_user_memory", AsyncMock(return_value={}))
    monkeypatch.setattr("app.services.agent_memory.load_memory", AsyncMock(return_value={}))
    read, fallback = _READS[name]
    async with _database() as db, db.sessions() as session:
        world = await _seed(session)
        if already_broken:
            await _lost(db, session)
        else:
            await _cut(db, session)

        assert await read(session, world) == fallback

        assert (await session.execute(select(User.id))).scalar_one() == world.user.id
        # The rows loaded before are still readable, without a reload.
        assert (world.agent.name, world.user.full_name) == ("Lead", "Alice")
        assert world.agent in session


async def test_the_reads_that_hold_a_turns_gates_are_made_again() -> None:
    """Their fallback would run the turn without its fleet's gates: a lost connection never gives it."""
    async with _database() as db, db.sessions() as session:
        world = await _seed(session)

        expected = await fleet_autonomy.fleet_autonomy_for_run(session, world.fleet_id)
        assert expected is not None
        await _cut(db, session)
        assert await fleet_autonomy.fleet_autonomy_for_run(session, world.fleet_id) == expected

        await _cut(db, session)
        assert await fleet_autonomy.fleet_enforces_at_tool_level(session, world.fleet_id) is True

        await _cut(db, session)
        assert (await fleet_runs.home_fleet_defaults(session, world.agent.id)).fleet_id == world.fleet_id


async def test_a_read_that_loses_its_connection_twice_is_an_error() -> None:
    async with _database() as db, db.sessions() as session:
        calls = []

        async def _read() -> None:
            calls.append(1)
            await _cut(db, session)
            await session.execute(text("SELECT 1"))

        with pytest.raises(sa_exc.DBAPIError):
            await read_again_if_lost(session, _read)
        assert len(calls) == 2


@pytest.mark.parametrize("work", ["unsaved", "changed", "flushed", "locked", "advisory"])
async def test_work_the_session_holds_is_never_dropped_silently(work: str) -> None:
    async with _database() as db, db.sessions() as session:
        world = await _seed(session)
        user_id = world.user.id
        if work == "changed":
            world.agent.name = "Renamed"
        elif work == "locked":
            await session.execute(select(User).where(User.id == world.user.id).with_for_update())
        elif work == "advisory":
            await session.execute(text("SELECT pg_advisory_xact_lock(7037)"))
        elif work == "flushed":
            session.add(_user())
            await session.flush()
        with session.no_autoflush:
            lost = await _lost(db, session)
        if work == "unsaved":
            session.add(_user())

        with pytest.raises(sa_exc.DBAPIError) as raised:
            await recover_session(session, lost)
        assert raised.value is lost

        # A caller that starts its unit of work over rolls back all the same.
        assert await recover_session(session, lost, discard_work=True) is True
        assert (await session.execute(select(User.id))).scalar_one() == user_id


async def test_a_write_committed_before_does_not_count_as_held() -> None:
    async with _database() as db, db.sessions() as session:
        session.add(_user())
        await session.commit()
        assert await recover_session(session, await _lost(db, session)) is True


async def test_an_error_that_leaves_the_session_usable_rolls_nothing_back() -> None:
    async with _database() as db, db.sessions() as session:
        user = _user()
        session.add(user)
        await session.flush()
        with pytest.raises(sa_exc.DBAPIError) as caught:
            async with session.begin_nested():
                await session.execute(text("SELECT 1 / 0"))

        assert session_needs_rollback(caught.value) is False
        assert await recover_session(session, caught.value) is False
        await session.commit()
        async with db.sessions() as check:
            assert (await check.execute(select(User.id))).scalar_one() == user.id


async def test_the_scope_gate_recovers_a_lost_connection_and_an_aborted_transaction() -> None:
    async with _database() as db, db.sessions() as session:
        await ctem_scope_gate_store._recover(session, await _lost(db, session))
        assert (await session.execute(text("SELECT 1"))).scalar_one() == 1

        # Aborted: rolled back whatever it held, PostgreSQL would refuse its commit.
        session.add(_user())
        await session.flush()
        with pytest.raises(sa_exc.DBAPIError):
            await session.execute(text("SELECT 1 / 0"))
        with pytest.raises(sa_exc.DBAPIError) as aborted:
            await session.execute(text("SELECT 1"))
        await ctem_scope_gate_store._recover(session, aborted.value)
        assert (await session.execute(select(User.id))).all() == []

        # A lost connection that takes unsaved work with it is raised.
        session.add(_user())
        await session.flush()
        lost = await _lost(db, session)
        with pytest.raises(sa_exc.DBAPIError):
            await ctem_scope_gate_store._recover(session, lost)


async def test_a_chat_turn_whose_memory_read_loses_its_connection_still_answers(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from app.services import persistent_memory
    from app.services.agent_chat import run_agent_chat

    _stub_turn(monkeypatch)
    loop = AsyncMock(return_value=ChatResponse(content="Two tickets are left.", model="fake-model"))
    monkeypatch.setattr("app.services.agent_chat.run_agent_loop", loop)
    monkeypatch.setattr("app.services.builtin_tools.memory._resolve_provider_model", AsyncMock(return_value=None))
    real = persistent_memory.load_persistent_context
    async with _database() as db, db.sessions() as session:

        async def _cut_then_read(on: Any, **kwargs: Any) -> str:
            await _cut(db, on)
            return await real(on, **kwargs)

        monkeypatch.setattr(persistent_memory, "load_persistent_context", _cut_then_read)
        user = _user()
        session.add(user)
        await session.flush()
        agent = _chat_agent(user)
        agent.memory_persistent_enabled = True
        session.add(agent)
        await session.commit()

        reply = await run_agent_chat(
            session,
            str(user.id),
            agent,
            [],
            "What is left before we ship?",
            meter_quota=False,
            prebuilt_llm=(SimpleNamespace(provider_name="fake"), "fake-model"),
        )
        await session.commit()

    assert reply == ("Two tickets are left.", None)
    assert "agent will run WITHOUT memory context" in caplog.text


async def _inboxes(session: Any, count: int) -> list[SimpleNamespace]:
    """*count* agents of one owner, each with an inbox and one open item."""
    user = _user()
    session.add(user)
    await session.flush()
    seeded = []
    for n in range(count):
        agent = Agent(id=uuid.uuid4(), name=f"Desk {n}", slug=f"desk-{n}-{uuid.uuid4().hex[:6]}", user_id=user.id)
        session.add(agent)
        await session.flush()
        inbox = Assignment(
            id=uuid.uuid4(),
            agent_id=agent.id,
            user_id=user.id,
            name=f"Inbox {n}",
            trigger_type="work_item",
            trigger_config={},
            prompt="Work the item.",
            enabled=True,
        )
        item = WorkItem(id=uuid.uuid4(), user_id=user.id, owner_agent_id=agent.id, title=f"Item {n}", status="open")
        session.add_all([inbox, item])
        seeded.append(SimpleNamespace(agent_id=agent.id, item_id=item.id))
    await session.commit()
    return seeded


async def _statuses(db: Any) -> dict[uuid.UUID, tuple[str, Any]]:
    async with db.sessions() as check:
        rows = await check.execute(select(WorkItem.id, WorkItem.status, WorkItem.claimed_by_agent_id))
        return {item_id: (status, holder) for item_id, status, holder in rows}


async def test_a_connection_lost_on_the_first_inbox_stops_no_other_and_strands_no_item(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _database() as db, db.sessions() as session:
        seeded = await _inboxes(session, 4)
        started: list[tuple[str, str]] = []
        lost_for: list[uuid.UUID] = []

        async def _trigger(*, assignment: Any, agent: Any, payload: dict[str, Any], db: Any, **_kwargs: Any) -> str:
            if not lost_for:
                lost_for.append(uuid.UUID(payload["work_item_id"]))
                await _cut(database, db)
            await db.execute(text("SELECT 1"))
            started.append((assignment.name, agent.name))
            return str(uuid.uuid4())

        database = db
        monkeypatch.setattr(autonomous, "trigger_assignment", _trigger)
        monkeypatch.setattr(autonomous, "_record_inbox_dispatch", AsyncMock())

        assert await autonomous._process_work_item_assignments(session) == 3

        assert len(started) == 3
        assert all(inbox.removeprefix("Inbox ") == agent.removeprefix("Desk ") for inbox, agent in started)
        statuses = await _statuses(db)
        assert len(statuses) == len(seeded)
        assert statuses[lost_for[0]] == ("open", None)
        assert sorted(status for status, _ in statuses.values()) == ["claimed", "claimed", "claimed", "open"]


async def test_a_claim_whose_answer_is_lost_is_handed_back(monkeypatch: pytest.MonkeyPatch) -> None:
    """The claim is committed, then its read-back fails: nobody knows it is held."""
    async with _database() as db, db.sessions() as session:
        [seeded] = await _inboxes(session, 1)
        real = work_item._read_back
        monkeypatch.setattr(work_item, "_read_back", AsyncMock(side_effect=[ConnectionError("connection lost"), None]))

        assert await autonomous._process_work_item_assignments(session) == 0

        monkeypatch.setattr(work_item, "_read_back", real)
        assert (await _statuses(db))[seeded.item_id] == ("open", None)
