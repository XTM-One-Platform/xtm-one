"""An administrator's agent cleans up what an unwanted run left on any agent (#7124).

Alice owns a private agent in no fleet; the administrator's own agent acts on
it. Each test is one acceptance criterion, on a real PostgreSQL: the memory, the
work items, the scheduled action, the refusals, the audit rows, the dry run and
the REST routes.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import select

from app.a2a.partner_scope import partner_task_scope
from app.api.v1 import agent_memory as memory_api
from app.api.v1 import work_items as wi_api
from app.models.agent_memory_entry import AgentMemoryEntry
from app.models.audit_log import AuditLog
from app.models.chat import Conversation
from app.models.work_item import WorkItem
from app.services import scheduled_work_item_runner as runner
from app.services.builtin_tools import build_work_item_tools
from app.services.builtin_tools.scheduling import build_scheduling_tools
from app.services.builtin_tools.user_admin import build_user_admin_tools
from app.services.fleet_oversight import OversightTurn, administrator_writer
from app.services.persistent_memory import load_persistent_entries
from tests.test_scheduled_work_items_postgres import _schedule, allowed  # noqa: F401 - a fixture
from tests.test_work_item_handed_to_owner_postgres import _fleet, _private_agent
from tests.test_work_item_workspace_scope_postgres import _make_user, _pointed_at_db, _temp_database

pytestmark = pytest.mark.integration

RUN_ID = str(uuid.uuid4())
REASON = "left by an unwanted run"
START = datetime(2026, 12, 1, tzinfo=UTC)


@dataclass
class World:
    sessions: Any
    admin: Any
    alice: Any
    carol: Any
    loner: Any
    conversation: Any
    admin_agent: Any
    carol_agent: Any
    loose_item: str
    fleet_item: str
    entries: dict[str, str]

    def turn(self, *, person: Any = None, agent: Any = None) -> OversightTurn:
        return OversightTurn(
            person_id=str((person or self.admin).id), agent_id=str((agent or self.admin_agent).id), run_id=RUN_ID
        )

    def cleanup(self, *, person: Any = None, oversight: OversightTurn | None = None) -> Any:
        who = person or self.admin
        return build_user_admin_tools(user_id=str(who.id), caller_is_admin=who.is_admin, oversight=oversight)[1]

    def work_items(self, *, person: Any = None, oversight: OversightTurn | None = None) -> Any:
        who = person or self.admin
        agent = self.admin_agent if who is self.admin else self.carol_agent
        return build_work_item_tools(
            SimpleNamespace(),  # type: ignore[arg-type]
            str(who.id),
            str(agent.id),
            acting_admin=who.is_admin,
            oversight=oversight,
        )[1]

    def scheduling(self, *, person: Any = None, oversight: OversightTurn | None = None) -> Any:
        who = person or self.admin
        agent = self.admin_agent if who is self.admin else self.carol_agent
        return build_scheduling_tools(
            user_id=str(who.id), agent_id=str(agent.id), agent_name=agent.name, oversight=oversight
        )[1]


@asynccontextmanager
async def _world() -> AsyncIterator[World]:
    async with _temp_database() as sessions:
        async with sessions() as session:
            admin = await _make_user(session, email="admin@example.com", is_admin=True)
            alice = await _make_user(session, email="alice@example.com")
            carol = await _make_user(session, email="carol@example.com")
            loner = await _private_agent(session, alice, name="Loner")
            desk = await _private_agent(session, alice, name="Desk")
            admin_agent = await _private_agent(session, admin, name="Overseer")
            carol_agent = await _private_agent(session, carol, name="Helper")
            await _fleet(session, alice, desk, name="Office")
            conversation = Conversation(user_id=alice.id, agent_id=loner.id, channel="web")
            items = [
                WorkItem(
                    id=uuid.uuid4(),
                    title=f"item of {agent.name}",
                    user_id=alice.id,
                    owner_agent_id=agent.id,
                    created_by_agent_id=agent.id,
                    status="open",
                )
                for agent in (loner, desk)
            ]
            ids = {name: uuid.uuid4() for name in ("before", "wrong_a", "wrong_b", "good", "wrong_state", "doomed")}

            def _entry(name: str, hours: int, **values: Any) -> AgentMemoryEntry:
                return AgentMemoryEntry(
                    id=ids[name],
                    agent_id=loner.id,
                    user_id=alice.id,
                    content=f"SECRET {name}",
                    memory_type=values.pop("memory_type", "learned"),
                    source="chat",
                    created_at=START + timedelta(hours=hours),
                    **values,
                )

            state = {"memory_type": "state", "subject_key": "deck:1"}
            session.add_all(
                [
                    conversation,
                    *items,
                    _entry("before", 0),
                    _entry(
                        "good",
                        1,
                        superseded_at=START + timedelta(hours=4),
                        superseded_by_id=ids["wrong_state"],
                        **state,
                    ),
                    _entry("wrong_a", 2),
                    _entry("wrong_b", 3),
                    _entry("wrong_state", 4, **state),
                    _entry("doomed", 5),
                ]
            )
            await session.commit()
        async with _pointed_at_db(sessions):
            yield World(
                sessions=sessions,
                admin=admin,
                alice=alice,
                carol=carol,
                loner=loner,
                conversation=conversation,
                admin_agent=admin_agent,
                carol_agent=carol_agent,
                loose_item=str(items[0].id),
                fleet_item=str(items[1].id),
                entries={name: str(value) for name, value in ids.items()},
            )


async def _call(executor: Any, name: str, **args: Any) -> str:
    handler = executor.handler(name)
    assert handler is not None, name
    return str(await handler(**args))


async def _prompt(world: World) -> set[str]:
    """What the next prompt of Alice's agent holds."""
    async with world.sessions() as db:
        rows = await load_persistent_entries(db, agent_id=str(world.loner.id), user_id=str(world.alice.id), limit=50)
        return {row.content.removeprefix("SECRET ") for row in rows}


async def _audit(world: World) -> list[AuditLog]:
    async with world.sessions() as db:
        return list((await db.execute(select(AuditLog).order_by(AuditLog.created_at))).scalars().all())


async def _snapshot(world: World) -> tuple[Any, ...]:
    """Every entry and item, as stored."""
    async with world.sessions() as db:
        entries = await db.execute(
            select(AgentMemoryEntry.id, AgentMemoryEntry.superseded_at, AgentMemoryEntry.superseded_by_id).order_by(
                AgentMemoryEntry.id
            )
        )
        items = await db.execute(select(WorkItem.id, WorkItem.status).order_by(WorkItem.id))
        return tuple(entries.all()), tuple(items.all())


async def test_the_memory_of_another_persons_agent_is_listed_retired_restored_and_deleted() -> None:
    async with _world() as world:
        assert await _prompt(world) == {"before", "wrong_a", "wrong_b", "wrong_state", "doomed"}
        tools = world.cleanup(oversight=world.turn())
        agent_id = str(world.loner.id)
        listed = json.loads(
            await _call(
                tools,
                "list_agent_memory_entries",
                agent_id=agent_id,
                created_from=(START + timedelta(hours=1)).isoformat(),
                created_to=(START + timedelta(hours=6)).isoformat(),
            )
        )
        assert listed["total"] == 5
        assert world.entries["before"] not in {entry["id"] for entry in listed["entries"]}
        good = next(entry for entry in listed["entries"] if entry["id"] == world.entries["good"])
        assert good["superseded_by_id"] == world.entries["wrong_state"]
        assert good["content"] == "SECRET good"

        async def _change(action: str, *names: str) -> dict[str, Any]:
            answer = await _call(
                tools,
                "change_agent_memory_entries",
                agent_id=agent_id,
                action=action,
                entry_ids=[world.entries[name] for name in names],
                reason=REASON,
                dry_run=False,
            )
            return dict(json.loads(answer))

        assert len((await _change("retire", "wrong_a", "wrong_b"))["changed"]) == 2
        restored = await _change("restore", "good")
        assert restored["retired_by_restore"] == [
            {"id": world.entries["wrong_state"], "replaced_by": world.entries["good"]}
        ]
        assert (await _change("delete", "doomed"))["changed"] == [world.entries["doomed"]]
        assert await _prompt(world) == {"before", "good"}

        rows = await _audit(world)
        assert sorted(row.action for row in rows) == ["delete", "read", "restore", "retire", "retire", "retire"]
        for row in rows:
            assert row.user_id == world.admin.id
            details = row.details or {}
            assert details["owner_user_id"] == str(world.alice.id)
            assert details["acting_agent_id"] == str(world.admin_agent.id)
            assert details["run_id"] == RUN_ID
            assert row.action == "read" or details["reason"] == REASON
            assert "SECRET" not in f"{row.summary} {json.dumps(details)}"


async def test_a_dry_run_writes_nothing_and_a_bulk_call_names_each_id_it_left() -> None:
    async with _world() as world:
        before = await _snapshot(world)
        tools = world.cleanup(oversight=world.turn())
        unknown = str(uuid.uuid4())
        answer = json.loads(
            await _call(
                tools,
                "change_agent_memory_entries",
                agent_id=str(world.loner.id),
                action="retire",
                entry_ids=[world.entries["wrong_a"], world.entries["good"], unknown, "nonsense"],
                reason=REASON,
            )
        )
        assert answer["dry_run"] is True
        assert answer["changed"] == [world.entries["wrong_a"]]
        assert {row["id"] for row in answer["unchanged"]} == {world.entries["good"], unknown, "nonsense"}
        assert all(row["reason"] for row in answer["unchanged"])
        items = json.loads(
            await _call(tools, "delete_work_items", work_item_ids=[world.loose_item, unknown], reason=REASON)
        )
        assert items["deleted"] == [world.loose_item]
        assert [row["id"] for row in items["unchanged"]] == [unknown]
        assert await _snapshot(world) == before
        assert await _audit(world) == []


@pytest.mark.parametrize("which", ["loose_item", "fleet_item"])
async def test_an_open_item_of_another_persons_agent_is_cancelled_then_deleted(which: str) -> None:
    async with _world() as world:
        item_id = getattr(world, which)
        await _call(
            world.work_items(oversight=world.turn()),
            "complete_work_item",
            work_item_id=item_id,
            status="cancelled",
            result=REASON,
        )
        async with world.sessions() as db:
            item = await db.get(WorkItem, uuid.UUID(item_id))
            assert item is not None
            assert item.status == "cancelled"
        answer = json.loads(
            await _call(
                world.cleanup(oversight=world.turn()),
                "delete_work_items",
                work_item_ids=[item_id],
                reason=REASON,
                dry_run=False,
            )
        )
        assert answer["deleted"] == [item_id]
        async with world.sessions() as db:
            assert await db.get(WorkItem, uuid.UUID(item_id)) is None
        rows = [row for row in await _audit(world) if str(row.entity_id) == item_id]
        assert [row.action for row in rows] == ["cancel", "delete"]
        for row in rows:
            details = row.details or {}
            assert row.user_id == world.admin.id
            assert details["owner_user_id"] == str(world.alice.id)
            assert details["acting_agent_id"] == str(world.admin_agent.id)
            assert details["reason"] == REASON


@pytest.mark.parametrize("through", ["tool", "rest"])
async def test_a_waiting_action_of_another_person_is_cancelled_and_never_runs(
    through: str,
    allowed: None,  # noqa: F811 - the imported fixture
) -> None:
    async with _world() as world:
        item_id = await _schedule(world.alice, world.loner, world.conversation)
        if through == "tool":
            tools = world.scheduling(oversight=world.turn())
            await _call(tools, "cancel_scheduled_work_item", work_item_id=item_id, reason=REASON)
        else:
            await wi_api.cancel_scheduled_work_item(item_id, user=world.admin)
        async with world.sessions() as db:
            assert await runner.dispatch_due_scheduled_work_items(db) == 0
            item = await db.get(WorkItem, uuid.UUID(item_id))
            assert item is not None
            assert item.status == "cancelled"
        cancels = [row for row in await _audit(world) if row.action == "cancel"]
        assert [(row.user_id, str(row.entity_id)) for row in cancels] == [(world.admin.id, item_id)]
        assert (cancels[0].details or {})["owner_user_id"] == str(world.alice.id)


@pytest.mark.parametrize("who", ["not_an_administrator", "embedded", "partner", "deactivated", "strict"])
async def test_anyone_else_is_refused_and_nothing_changes(
    who: str,
    allowed: None,  # noqa: F811 - the imported fixture
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _world() as world:
        scheduled = await _schedule(world.alice, world.loner, world.conversation)
        person = world.carol if who == "not_an_administrator" else world.admin
        agent = world.carol_agent if who == "not_an_administrator" else world.admin_agent
        # An embedded, a channel or an API turn opens no oversight turn.
        oversight = None if who == "embedded" else world.turn(person=person, agent=agent)
        if who == "deactivated":
            async with world.sessions() as db:
                (await db.get(type(world.admin), world.admin.id)).is_active = False
                await db.commit()
        if who == "strict":
            monkeypatch.setattr(
                "app.core.security_options.security_option", lambda name: name == "agent_tools_strict_admin_access"
            )
        before = await _snapshot(world)
        audited = len(await _audit(world))
        cleanup = world.cleanup(person=person, oversight=oversight)
        with partner_task_scope(who == "partner"):
            assert await administrator_writer(oversight) is None
            for name, args in (
                ("list_agent_memory_entries", {"agent_id": str(world.loner.id)}),
                (
                    "change_agent_memory_entries",
                    {
                        "agent_id": str(world.loner.id),
                        "action": "delete",
                        "entry_ids": [world.entries["doomed"]],
                        "reason": REASON,
                        "dry_run": False,
                    },
                ),
                ("list_agent_work_items", {}),
                ("delete_work_items", {"work_item_ids": [world.loose_item], "reason": REASON, "dry_run": False}),
            ):
                answer = await _call(cleanup, name, **args)
                assert answer.startswith("Refused"), (name, answer)
                assert "SECRET" not in answer
            await _call(
                world.work_items(person=person, oversight=oversight),
                "complete_work_item",
                work_item_id=world.loose_item,
                status="cancelled",
                result=REASON,
            )
            await _call(
                world.scheduling(person=person, oversight=oversight),
                "cancel_scheduled_work_item",
                work_item_id=scheduled,
            )
        assert await _snapshot(world) == before
        assert len(await _audit(world)) == audited


async def test_the_rest_routes_give_the_administrator_the_same_result() -> None:
    from fastapi import HTTPException

    async with _world() as world:
        agent_id = str(world.loner.id)
        body = memory_api.ChangeMemoryRequest(action="restore", entry_ids=[world.entries["good"]], reason=REASON)
        async with world.sessions() as db:
            listed = await memory_api.list_agent_memories(agent_id, None, user=world.admin, db=db)  # type: ignore[arg-type]
            assert {entry["id"] for entry in listed["entries"]} == set(world.entries.values())
            changed = await memory_api.change_agent_memories(agent_id, body, None, user=world.admin, db=db)  # type: ignore[arg-type]
            assert changed["changed"] == [world.entries["good"]]
        async with world.sessions() as db:
            with pytest.raises(HTTPException) as refused:
                await memory_api.change_agent_memories(agent_id, body, None, user=world.carol, db=db)  # type: ignore[arg-type]
            assert refused.value.status_code == 404
        assert "good" in await _prompt(world)
        assert "wrong_state" not in await _prompt(world)
        assert sorted(row.action for row in await _audit(world)) == ["read", "restore", "retire"]


@pytest.mark.parametrize(
    ("company_managed", "person", "chosen", "opens"),
    [(False, True, False, True), (True, True, True, True), (True, True, False, False), (False, False, False, False)],
)
def test_a_run_opens_the_reach_only_for_a_person_it_acts_for(
    company_managed: bool, person: bool, chosen: bool, opens: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.services import assignment_engine

    monkeypatch.setattr(assignment_engine, "_run_person_chosen", lambda _run, _assignment: chosen)
    run = SimpleNamespace(
        id=uuid.uuid4(),
        agent_id=uuid.uuid4(),
        user_id=uuid.uuid4() if person else None,
        is_company_managed=company_managed,
    )
    turn = assignment_engine._run_oversight(run, None)  # type: ignore[arg-type]
    assert (turn is not None) is opens
