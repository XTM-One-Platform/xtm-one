"""Two connected fleets with different owners hear the items they hand to each other, on PostgreSQL.

* **Heard:** the owner agent's listener wakes on an item another person's agent
  handed to it, and an agent named by the completion's fleet impact on that
  completion, on the grants that already let the owner agent read the item:
  the agent shared, the fleets connected, or a handover.
* **Same inbox as before:** the item is dispatched to the owner agent's inbox.
* **Refused:** naming another person's agent on an item without one of those
  grants wakes nothing.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any

import pytest

import app.services.platform_events as pe
import app.services.work_item as wi_service
from app.models.assignment import Assignment
from app.models.fleet import FleetMember
from app.models.work_item import WorkItem
from app.services.company_managed_writes import agent_writer
from tests.test_work_item_handed_to_owner_postgres import _fleet, _hand, _private_agent
from tests.test_work_item_workspace_scope_postgres import _make_user, _pointed_at_db, _temp_database

pytestmark = pytest.mark.integration

EVENTS = ["work_item.note_added", "work_item.completed"]


def _listener(agent: Any, *, name: str, scope: str = "own", user_id: Any = None) -> Assignment:
    return Assignment(
        id=uuid.uuid4(),
        agent_id=agent.id,
        user_id=user_id or agent.user_id,
        name=name,
        trigger_type="platform_event",
        trigger_config={"event": EVENTS, "scope": scope},
        prompt="Listen.",
        enabled=True,
    )


@asynccontextmanager
async def _two_fleets(monkeypatch: pytest.MonkeyPatch, *, connected: bool) -> AsyncIterator[SimpleNamespace]:
    """Alice's Sales fleet and Bob's Office fleet, a listener on each agent; the names heard."""
    heard: list[str] = []

    async def deliver(_name: str, _payload: Mapping[str, Any], _sub: Any, assignment: Any, _agent: Any) -> str:
        heard.append(assignment.name)
        return "started"

    monkeypatch.setattr(pe, "_deliver", deliver)
    async with _temp_database() as sessions:
        async with sessions() as session:
            alice = await _make_user(session, email="alice@example.com")
            bob = await _make_user(session, email="bob@example.com")
            sales = await _private_agent(session, alice, name="Sales desk")
            office = await _private_agent(session, bob, name="Office desk")
            colleague = await _private_agent(session, bob, name="Office colleague")
            reviewer = await _private_agent(session, bob, name="Office reviewer")
            sales_fleet = await _fleet(session, alice, sales, name="Sales")
            office_fleet = await _fleet(session, bob, office, name="Office")
            for member in (colleague, reviewer):
                session.add(FleetMember(id=uuid.uuid4(), fleet_id=office_fleet.id, agent_id=member.id, role="member"))
            if connected:
                session.add(
                    FleetMember(
                        id=uuid.uuid4(), fleet_id=office_fleet.id, target_fleet_id=sales_fleet.id, role="connected"
                    )
                )
            session.add_all(
                [
                    _listener(sales, name="sales"),
                    _listener(office, name="office"),
                    _listener(colleague, name="office fleet", scope="fleet"),
                    _listener(reviewer, name="reviewer"),
                    # An automation another person put on the agent runs as that person.
                    _listener(office, name="alice on office", user_id=alice.id),
                ]
            )
            await session.commit()
        async with _pointed_at_db(sessions):
            yield SimpleNamespace(
                sessions=sessions,
                alice=alice,
                bob=bob,
                sales=sales,
                office=office,
                reviewer=reviewer,
                fleet=sales_fleet,
                heard=heard,
            )


async def _raise(world: Any, item_id: str, name: str = "work_item.note_added", **changes: Any) -> set[str]:
    async with world.sessions() as session:
        item = await session.get(WorkItem, uuid.UUID(item_id))
        for field, value in changes.items():
            setattr(item, field, value)
        await session.commit()
        payload = pe.work_item_data(item, completed=name == "work_item.completed")
    world.heard.clear()
    await pe._dispatch_assignments(name, {**payload, "event": name, "event_id": str(uuid.uuid4())})
    return set(world.heard)


async def test_an_item_handed_between_two_connected_fleets_wakes_both(monkeypatch: pytest.MonkeyPatch) -> None:
    async with _two_fleets(monkeypatch, connected=True) as world:
        item = await _hand(creator=world.alice, creating_agent=world.sales, owner_agent=world.office, title="handed")
        both = {"sales", "office", "office fleet"}
        # Alice's own automation on Bob's agent already heard her items, and still does.
        assert await _raise(world, item["id"]) == both | {"alice on office"}
        assert await _raise(world, item["id"], "work_item.completed", status="done") == both | {"alice on office"}

        inbox = await wi_service.list_dispatchable_work_items(
            owner_agent_id=str(world.office.id),
            user_id=str(world.bob.id),
            writer=agent_writer(is_company_managed=False, agent_id=world.office.id),
        )
        assert [i["id"] for i in inbox] == []  # done above
        async with world.sessions() as session:
            (await session.get(WorkItem, uuid.UUID(item["id"]))).status = "open"
            await session.commit()
        inbox = await wi_service.list_dispatchable_work_items(
            owner_agent_id=str(world.office.id),
            user_id=str(world.bob.id),
            writer=agent_writer(is_company_managed=False, agent_id=world.office.id),
        )
        assert [i["id"] for i in inbox] == [item["id"]]


async def test_an_item_filed_in_a_workspace_the_other_owner_cannot_open_is_heard(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _two_fleets(monkeypatch, connected=True) as world:
        item = await _hand(creator=world.alice, creating_agent=world.sales, owner_agent=world.office, title="filed")
        heard = await _raise(world, item["id"], workspace_id=world.fleet.workspace_id)
        assert {"sales", "office", "office fleet"} <= heard


async def test_a_completion_reaches_the_agent_its_impact_names_in_the_connected_fleet(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _two_fleets(monkeypatch, connected=True) as world:
        item = await _hand(creator=world.alice, creating_agent=world.sales, owner_agent=world.office, title="impact")
        impact = {"targets": [str(world.reviewer.id)], "kind": "retest", "instructions": "Look again."}
        assert "reviewer" not in await _raise(world, item["id"], fleet_impact=impact)
        heard = await _raise(world, item["id"], "work_item.completed", status="done", fleet_impact=impact)
        assert {"sales", "office", "office fleet", "reviewer"} <= heard


async def test_naming_an_agent_no_grant_reaches_wakes_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    async with _two_fleets(monkeypatch, connected=False) as world:
        item = await _hand(creator=world.alice, creating_agent=world.sales, owner_agent=world.sales, title="mine")
        heard = await _raise(world, item["id"], owner_agent_id=world.office.id)
        assert heard == {"sales", "alice on office"}
        heard = await _raise(world, item["id"], workspace_id=world.fleet.workspace_id)
        assert heard == {"sales", "alice on office"}
