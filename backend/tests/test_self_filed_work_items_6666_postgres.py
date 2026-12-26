"""What an agent files for itself while acting for a person who cannot open it (#6666).

A hands over to B; P may open A only; O owns A and B; B is also shared with Q;
C belongs to Q. B, consulted by A, acts for P: the work item, the one-off and
the shared entry it creates then are not lost to its own later runs.
"""

from __future__ import annotations

import importlib.util
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

import app.services.shared_state as states
import app.services.work_item as wi
from app.models.agent import Agent
from app.models.fleet import FLEET_ROLE_MEMBER, Fleet, FleetMember
from app.models.shared_state import SharedState
from app.models.user import User
from app.models.work_item import WorkItem
from app.models.workspace import Workspace
from app.services import coordination_scope
from app.services import scheduled_work_items as swi
from app.services.builtin_tools import build_shared_state_tools
from app.services.builtin_tools.scheduling import SCHEDULE_TOOL, build_scheduling_tools
from app.services.builtin_tools.work_items import _full_item_text
from app.services.company_managed_writes import CompanyManagedWriter, agent_writer
from app.services.coordination_scope import read_home_fleet
from app.services.work_item_blocked_refs import ask_is_complete
from app.services.work_item_context import with_requester
from app.tools.base import ToolCall
from tests.scratch_database import ALL_TABLES, ScratchDatabase, scratch_database

pytestmark = pytest.mark.integration

_REVISION = Path(__file__).resolve().parents[1] / "alembic" / "versions" / "s6666selfitem1_park_old_self_filed_items.py"


@pytest.fixture(autouse=True)
def _real_home_fleet(monkeypatch: pytest.MonkeyPatch) -> None:
    """The suite's conftest answers "no fleet" for every agent; these tests seed theirs."""
    monkeypatch.setattr(coordination_scope, "read_home_fleet", read_home_fleet)


@dataclass
class World:
    db: ScratchDatabase
    person: User
    owner: User
    other: User
    a: Agent
    b: Agent
    c: Agent


@asynccontextmanager
async def _world() -> AsyncIterator[World]:
    async with scratch_database("selffiled", tables=ALL_TABLES, extensions=("vector",)) as db:
        async with db.sessions() as session:
            person, owner, other = (
                User(id=uuid.uuid4(), email=f"{n}@example.com", full_name=n, hashed_password="x", role="user")
                for n in ("person", "owner", "other")
            )
            session.add_all([person, owner, other])
            await session.flush()
            a = Agent(id=uuid.uuid4(), name="A", user_id=owner.id, shared_user_ids=[str(person.id)])
            b = Agent(id=uuid.uuid4(), name="B", user_id=owner.id, shared_user_ids=[str(other.id)])
            c = Agent(id=uuid.uuid4(), name="C", user_id=other.id)
            a.handover_agent_ids = [str(b.id)]
            a.handover_types = {str(b.id): "consult"}
            session.add_all([a, b, c])
            await session.flush()
            for agent in (a, b):
                slug = f"fleet-{agent.name.lower()}"
                workspace = Workspace(id=uuid.uuid4(), name=slug, slug=slug, user_id=owner.id)
                session.add(workspace)
                await session.flush()
                fleet = Fleet(id=uuid.uuid4(), name=slug, slug=slug, workspace_id=workspace.id, user_id=owner.id)
                fleet.orchestrator_agent_id = agent.id
                session.add(fleet)
                await session.flush()
                session.add(FleetMember(id=uuid.uuid4(), fleet_id=fleet.id, agent_id=agent.id, role=FLEET_ROLE_MEMBER))
            await session.commit()
        yield World(db, person, owner, other, a, b, c)


def _as(agent: Agent) -> CompanyManagedWriter:
    return agent_writer(is_company_managed=False, agent_id=agent.id)


async def _file(w: World, creator: Agent) -> str:
    item = await wi.create_work_item(
        title="follow-up",
        user_id=str(w.person.id),
        owner_agent_id=str(w.b.id),
        created_by_agent_id=str(creator.id),
        workspace_id=None,
        writer=_as(creator),
    )
    return str(item["id"])


async def _inbox(w: World) -> set[str]:
    rows = await wi.list_dispatchable_work_items(
        owner_agent_id=str(w.b.id),
        user_id=str(w.owner.id),
        writer=_as(w.b),
        run_user_id=str(w.owner.id),
        run_reads_items=True,
    )
    return {str(row["id"]) for row in rows}


@pytest.mark.parametrize("filed_by", ["itself", "a hand-off"])
async def test_who_reads_an_item_filed_while_acting_for_the_person(filed_by: str) -> None:
    """A self-filed item is read by exactly whom a hand-off from A is, no one more."""
    async with _world() as w:
        item = await _file(w, w.b if filed_by == "itself" else w.a)
        readers = {
            "B for its owner": (w.owner, w.b),
            "B for another person": (w.other, w.b),
            "C for another person": (w.other, w.c),
            "the person": (w.person, None),
            "another person": (w.other, None),
        }
        seen = {
            name: await wi.get_work_item(item, user_id=str(user.id), reader=_as(agent) if agent else None) is not None
            for name, (user, agent) in readers.items()
        }
        assert seen == {
            "B for its owner": True,
            "B for another person": True,
            "C for another person": False,
            "the person": True,
            "another person": False,
        }
        assert item in await _inbox(w)
        stranger: dict[str, Any] = {"user_id": str(w.other.id), "writer": _as(w.c)}
        assert not (await wi.claim_work_item(item, agent_id=str(w.c.id), **stranger)).get("claimed")
        assert await wi.complete_work_item(item, result="no", **stranger) is None
        mine: dict[str, Any] = {"user_id": str(w.owner.id), "writer": _as(w.b)}
        assert (await wi.claim_work_item(item, agent_id=str(w.b.id), **mine))["claimed"]
        done = await wi.complete_work_item(item, result="done", **mine)
        assert done is not None and done["status"] == "done"


async def test_the_events_of_a_self_filed_item_reach_its_owner_agent_only() -> None:
    async with _world() as w, w.db.sessions() as session:
        reached = await wi.agents_reached_by_hand_off(
            session,
            user_id=w.person.id,
            created_by_agent_id=w.b.id,
            agent_ids=[w.b.id, w.c.id],
            owner_agent_id=w.b.id,
        )
        assert reached == {str(w.b.id): str(w.owner.id)}


async def test_an_item_no_grant_reaches_is_still_refused_at_creation() -> None:
    async with _world() as w:
        with pytest.raises(wi.OwnerAgentUnreachableError, match="'B'"):
            await _file(w, w.c)


async def test_the_dispatched_run_is_told_who_asked(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services import autonomous

    async with _world() as w, w.db.sessions() as session:
        item = await wi.get_work_item(await _file(w, w.b), user_id=str(w.owner.id), reader=_as(w.b))
        assert item is not None
        sent: list[dict[str, Any]] = []

        async def _trigger(**kwargs: Any) -> str:
            sent.append(kwargs["payload"]["work_item"])
            return str(uuid.uuid4())

        monkeypatch.setattr(autonomous, "trigger_assignment", _trigger)
        assignment: Any = SimpleNamespace(id=uuid.uuid4(), name="Inbox", user_id=w.owner.id, run_as_user_id=None)
        await autonomous._dispatch_inbox_item(
            session, assignment, w.b, item, owner_user_id=str(w.owner.id), writer=_as(w.b), cap=1
        )
        assert sent[0]["requested_by"] == {
            "user_id": str(w.person.id),
            "name": "person",
            "email": "person@example.com",
        }
        # A run that acts for that person is told nothing it does not know.
        assert await with_requester(session, item, acts_for=w.person.id) == item


def test_the_read_never_sends_the_owner_agent_to_itself() -> None:
    item = {"id": "i", "title": "t", "status": "open", "priority": "medium", "peer_read_only": True}
    assert "write to its owner agent instead" in _full_item_text(item, [], 0, True)
    own = _full_item_text({**item, "reader_is_owner": True}, [], 0, True)
    assert "write to its owner agent" not in own and "this agent owns the item" in own


# -- one-offs -------------------------------------------------------------------


async def _schedule(w: World, user: User) -> str:
    _, executor = build_scheduling_tools(user_id=str(user.id), agent_id=str(w.b.id), agent_name="B")
    arguments = {
        "title": "Check back",
        "due_at": (datetime.now(UTC) + timedelta(hours=2)).isoformat(),
        "mode": "instruction",
        "prompt": "Check the answer",
    }
    return str((await executor.execute_tool(ToolCall(id="c", name=SCHEDULE_TOOL, arguments=arguments))).content)


async def test_a_one_off_its_runner_would_refuse_is_refused_at_once(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(swi, "scheduling_enabled", lambda: True)
    async with _world() as w:
        answer = await _schedule(w, w.person)
        assert answer.startswith("Error:")
        assert "cannot use the agent B" in answer and "not_before" in answer and str(w.b.id) in answer
        async with w.db.sessions() as session:
            assert (await session.execute(select(func.count()).select_from(WorkItem))).scalar_one() == 0
        # Whoever may use the agent schedules as before.
        assert (await _schedule(w, w.other)).startswith("Scheduled")


# -- shared state ---------------------------------------------------------------


async def _state_tool(w: World, user: User, agent: Agent, tool: str, **arguments: Any) -> str:
    async with w.db.sessions() as session:
        _, executor = build_shared_state_tools(session, str(user.id), str(agent.id))
        return str((await executor.execute_tool(ToolCall(id="c", name=tool, arguments=arguments))).content)


async def _entries(session: AsyncSession) -> list[SharedState]:
    return list((await session.execute(select(SharedState))).scalars())


@pytest.mark.parametrize("tool", ["resolve_shared_state", "delete_shared_state"])
async def test_the_agent_clears_an_entry_it_left_in_a_persons_scope(tool: str) -> None:
    async with _world() as w:
        written = await _state_tool(w, w.person, w.b, "set_shared_state", key="k", value_json='{"secret": 1}')
        assert "PERSONAL ENTRY" in written and str(w.person.id) in written
        # Neither read nor written from another run: a write there makes the fleet's own entry.
        assert "No shared state found" in await _state_tool(w, w.owner, w.b, "get_shared_state", key="k")
        assert "No shared state found" in await _state_tool(w, w.other, w.c, tool, key="k")
        cleared = await _state_tool(w, w.owner, w.b, tool, key="k")
        assert cleared.startswith(("Resolved", "Purged")) and "secret" not in cleared
        async with w.db.sessions() as session:
            assert [e.status for e in await _entries(session)] == (["resolved"] if tool.startswith("resolve") else [])


async def test_an_entry_of_the_fleet_workspace_is_not_called_personal() -> None:
    async with _world() as w:
        written = await _state_tool(w, w.owner, w.b, "set_shared_state", key="k", value_json='{"n": 1}')
        assert written.startswith("Saved") and "PERSONAL ENTRY" not in written
        async with w.db.sessions() as session:
            assert [e.workspace_id is not None for e in await _entries(session)] == [True]


async def test_an_owner_label_alone_gives_no_reach_and_several_entries_are_named() -> None:
    async with _world() as w:
        async with w.db.sessions() as session:
            # Labelled as B's by someone else: B did not create it.
            session.add(SharedState(key="label", value={}, user_id=w.person.id, owner_agent_id=w.b.id))
            for user in (w.person, w.other):
                session.add(
                    SharedState(
                        key="twice", value={}, user_id=user.id, owner_agent_id=w.b.id, created_by_agent_id=w.b.id
                    )
                )
            await session.commit()
            ids = {e.user_id: str(e.id) for e in await _entries(session) if e.key == "twice"}
        assert await states.delete_state(user_id=str(w.owner.id), key="label", writer=_as(w.b)) is False
        answer = await _state_tool(w, w.owner, w.b, "delete_shared_state", key="twice")
        assert answer.startswith("Error:") and all(i in answer for i in ids.values())
        await _state_tool(w, w.owner, w.b, "delete_shared_state", key=ids[w.person.id])
        async with w.db.sessions() as session:
            assert {e.user_id for e in await _entries(session) if e.key == "twice"} == {w.other.id}


# -- the items from before the grant -----------------------------------------------


def _load_revision() -> Any:
    spec = importlib.util.spec_from_file_location("s6666selfitem1_rows", _REVISION)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


async def _migrate(db: ScratchDatabase, step: Any) -> None:
    def _call(sync_conn: Any) -> None:
        context = MigrationContext.configure(sync_conn)
        with Operations.context(context), context.begin_transaction():
            step()

    async with db.engine.connect() as conn:
        await conn.run_sync(_call)


async def test_an_old_item_is_parked_once_closable_by_its_agent_and_never_started() -> None:
    revision = _load_revision()
    ref = {"repo": "acme/app", "kind": "pull_request", "number": 1, "release_on": "merged"}
    async with _world() as w:

        def item(title: str, **over: Any) -> WorkItem:
            base = {"user_id": w.person.id, "owner_agent_id": w.b.id, "created_by_agent_id": w.b.id, "status": "open"}
            return WorkItem(id=uuid.uuid4(), title=title, payload={"n": 1}, **{**base, **over})

        async with w.db.sessions() as session:
            home = (await session.execute(select(Workspace).where(Workspace.slug == "fleet-b"))).scalar_one()
            old = [item("open"), item("waits", status="blocked", blocked_on_refs=[ref], blocked_reason="the merge")]
            # Reached before the grant, or not an inbox's: left alone.
            kept = [
                item("the owner's", user_id=w.owner.id),
                item("a person who may open the agent", user_id=w.other.id),
                item("handed", created_by_agent_id=w.a.id),
                item("in the fleet workspace", workspace_id=home.id),
                item("finished", status="done"),
                item("one-off", action_mode="instruction"),
            ]
            session.add_all([*old, *kept])
            await session.commit()
        async with w.db.engine.begin() as conn:
            await conn.execute(text("ALTER TABLE shared_states DROP COLUMN created_by_agent_id"))

        async def rows() -> dict[str, WorkItem]:
            async with w.db.sessions() as session:
                return {i.title: i for i in (await session.execute(select(WorkItem))).scalars()}

        await _migrate(w.db, revision.upgrade)
        first = await rows()
        for title in ("open", "waits"):
            parked = first[title]
            assert parked.status == "blocked" and parked.needs_human and ask_is_complete(parked.ask)
            assert parked.blocked_on_refs is None and parked.blocked_reason == revision._REASON
        assert {i.title: i.status for i in kept} == {i.title: first[i.title].status for i in kept}
        assert not {str(i.id) for i in old} & await _inbox(w)

        # A re-run parks nothing twice; the downgrade puts back what it found.
        await _migrate(w.db, revision.upgrade)
        assert len((await rows())["open"].claim_notes or []) == 1
        await _migrate(w.db, revision.downgrade)
        back = await rows()
        assert back["open"].status == "open" and back["open"].payload == {"n": 1} and not back["open"].ask
        assert back["waits"].status == "blocked" and back["waits"].blocked_on_refs == [ref]
        assert back["waits"].blocked_reason == "the merge" and not back["waits"].needs_human

        await _migrate(w.db, revision.upgrade)
        mine: dict[str, Any] = {"user_id": str(w.owner.id), "writer": _as(w.b)}
        closed = await wi.complete_work_item(str(old[0].id), result="already solved", **mine)
        assert closed is not None and closed["status"] == "done"
        # An item filed after the deploy is started as any other.
        assert await _file(w, w.b) in await _inbox(w)
