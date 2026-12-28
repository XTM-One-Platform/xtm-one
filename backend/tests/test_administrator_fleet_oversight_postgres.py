"""An administrator keeps the oversight of a fleet another person owns, on PostgreSQL.

* **Reads:** the work items and shared state of a personal fleet, filed in no
  workspace, are read by an administrator, in the lists, the counts and by id,
  the same before and after the fleet changes owner.
* **Agents:** an agent acting for an administrator reads them too; strict admin
  access for agent tools keeps it out.
* **Actions:** an administrator cancels, reassigns and deletes on those rows, each
  recorded in the audit log under their name.
* **No fleet:** an administrator opens and changes any agent's item by id, audited
  (#7124); it stays out of their lists, and its shared state stays private.
* **Unchanged:** a person who is not an administrator reads nothing more.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any

import pytest
from sqlalchemy import select

import app.services.shared_state as state_service
import app.services.work_item as wi_service
from app.api.v1 import shared_state as state_api
from app.api.v1 import work_items as wi_api
from app.models.audit_log import AuditLog
from app.models.shared_state import SharedState
from app.models.work_item import WorkItem
from app.services.company_managed_writes import agent_writer
from tests.test_work_item_handed_to_owner_postgres import _fleet, _private_agent
from tests.test_work_item_workspace_scope_postgres import _make_user, _pointed_at_db, _temp_database

pytestmark = pytest.mark.integration


@dataclass
class World:
    sessions: Any
    admin: Any
    alice: Any
    bob: Any
    fleet: Any
    fleet_agent: Any
    admin_agent: Any
    fleet_item: str
    loose_item: str
    fleet_state: str
    loose_state: str

    async def give_to_bob(self) -> None:
        from app.models.agent import Agent
        from app.models.fleet import Fleet

        async with self.sessions() as session:
            (await session.get(Fleet, self.fleet.id)).user_id = self.bob.id
            (await session.get(Agent, self.fleet_agent.id)).user_id = self.bob.id
            await session.commit()


@asynccontextmanager
async def _world() -> AsyncIterator[World]:
    async with _temp_database() as sessions:
        async with sessions() as session:
            admin = await _make_user(session, email="admin@example.com")
            admin.role = "admin"
            alice = await _make_user(session, email="alice@example.com")
            bob = await _make_user(session, email="bob@example.com")
            fleet_agent = await _private_agent(session, alice, name="Desk")
            loose_agent = await _private_agent(session, alice, name="Loner")
            admin_agent = await _private_agent(session, admin, name="Overseer")
            fleet = await _fleet(session, alice, fleet_agent, name="Office")
            rows = [
                WorkItem(
                    id=uuid.uuid4(),
                    title=f"item of {agent.name}",
                    user_id=alice.id,
                    owner_agent_id=agent.id,
                    created_by_agent_id=agent.id,
                    status="open",
                    correlation_key=f"desk:{agent.name}",
                )
                for agent in (fleet_agent, loose_agent)
            ]
            states = [
                SharedState(
                    id=uuid.uuid4(), key=f"desk:{agent.name}", value={"n": 1}, user_id=alice.id, owner_agent_id=agent.id
                )
                for agent in (fleet_agent, loose_agent)
            ]
            session.add_all([*rows, *states])
            await session.commit()
        async with _pointed_at_db(sessions):
            yield World(
                sessions=sessions,
                admin=admin,
                alice=alice,
                bob=bob,
                fleet=fleet,
                fleet_agent=fleet_agent,
                admin_agent=admin_agent,
                fleet_item=str(rows[0].id),
                loose_item=str(rows[1].id),
                fleet_state=str(states[0].id),
                loose_state=str(states[1].id),
            )


async def _items(user: Any, **params: Any) -> set[str]:
    return {row["id"] for row in await wi_api.list_work_items(user=user, **params)}


async def _states(user: Any, **params: Any) -> set[str]:
    return {row["id"] for row in await state_api.list_shared_state(user=user, **params)}


async def _audited(world: World) -> list[tuple[str, uuid.UUID | None, str]]:
    async with world.sessions() as session:
        rows = (await session.execute(select(AuditLog).order_by(AuditLog.created_at))).scalars().all()
    return [(row.action, row.user_id, str(row.entity_id)) for row in rows]


async def test_an_administrator_reads_the_work_items_of_a_fleet_whoever_owns_it() -> None:
    async with _world() as world:
        for transfer in (False, True):
            if transfer:
                await world.give_to_bob()
            fleet = str(world.fleet.id)
            assert await _items(world.admin) == {world.fleet_item}
            assert await _items(world.admin, fleet=fleet) == {world.fleet_item}
            assert (await wi_api.count_work_items(user=world.admin, fleet=fleet))["count"] == 1
            assert (await wi_api.count_work_items_by_status(user=world.admin, fleet=fleet))["open"] == 1
            read = await wi_api.get_work_item(world.fleet_item, user=world.admin)
            assert read["id"] == world.fleet_item
            assert read["can_write"] is True


async def test_an_administrator_reads_the_shared_state_of_a_fleet_whoever_owns_it() -> None:
    async with _world() as world:
        for transfer in (False, True):
            if transfer:
                await world.give_to_bob()
            fleet = str(world.fleet.id)
            assert await _states(world.admin) == {world.fleet_state}
            assert await _states(world.admin, fleet=fleet) == {world.fleet_state}
            assert (await state_api.count_shared_state(user=world.admin, fleet=fleet))["count"] == 1
            read = await state_api.get_shared_state(world.fleet_state, user=world.admin)
            assert read["id"] == world.fleet_state


async def test_an_agent_acting_for_an_administrator_reads_the_fleet_and_strict_access_keeps_it_out(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _world() as world:
        user_id = str(world.admin.id)
        for strict, expected in ((False, True), (True, False)):
            monkeypatch.setattr("app.core.security_options.security_option", lambda _name, value=strict: value)
            for company_managed, run_as in ((False, user_id), (True, None)):
                reader = agent_writer(
                    is_company_managed=company_managed, agent_id=world.admin_agent.id, acting_admin=True
                )
                read = await wi_service.get_work_item(world.fleet_item, user_id=run_as, reader=reader)
                listed = {i["id"] for i in await wi_service.list_work_items(user_id=run_as, reader=reader)}
                states = {s["id"] for s in await state_service.list_states(user_id=run_as, reader=reader)}
                assert (read is not None) is expected
                assert listed == ({world.fleet_item} if expected else set())
                assert states == ({world.fleet_state} if expected else set())
                assert await wi_service.count_work_items(user_id=run_as, reader=reader) == len(listed)
                assert await state_service.count_states(user_id=run_as, reader=reader) == len(states)


async def test_an_agent_acting_for_an_administrator_never_writes_or_folds_onto_the_fleet() -> None:
    async with _world() as world:
        user_id = str(world.admin.id)
        writer = agent_writer(is_company_managed=False, agent_id=world.admin_agent.id, acting_admin=True)
        read = await wi_service.get_work_item(world.fleet_item, user_id=user_id, reader=writer)
        assert read is not None and read["peer_read_only"] is True
        assert read["oversight_read"] is True
        assert await wi_service.update_work_item(world.fleet_item, user_id=user_id, title="x", writer=writer) is None
        # The key another person's fleet uses is free for the administrator's own entry.
        written = await state_service.upsert_state(user_id=user_id, key="desk:Desk", value={"n": 2}, writer=writer)
        assert written is not None and written["id"] != world.fleet_state


async def test_an_administrator_acts_on_the_items_of_a_fleet_and_each_action_is_audited() -> None:
    async with _world() as world:
        await world.give_to_bob()
        moved = await wi_api.update_work_item(
            world.fleet_item, wi_api.WorkItemUpdate(owner_agent_id=str(world.admin_agent.id)), user=world.admin
        )
        assert moved["owner_agent_id"] == str(world.admin_agent.id)
        done = await wi_api.complete_work_item(
            world.fleet_item, wi_api.WorkItemComplete(status="cancelled"), user=world.admin
        )
        assert done["status"] == "cancelled"
        reopened = await wi_api.update_work_item(
            world.fleet_item, wi_api.WorkItemUpdate(status="open"), user=world.admin
        )
        assert reopened["status"] == "open"
        await wi_api.delete_work_item(world.fleet_item, user=world.admin)
        await state_api.resolve_shared_state(world.fleet_state, user=world.admin)
        await state_api.delete_shared_state(world.fleet_state, user=world.admin)

        assert await _audited(world) == [
            ("reassign", world.admin.id, world.fleet_item),
            ("cancel", world.admin.id, world.fleet_item),
            ("reopen", world.admin.id, world.fleet_item),
            ("delete", world.admin.id, world.fleet_item),
            ("resolve", world.admin.id, world.fleet_state),
            ("delete", world.admin.id, world.fleet_state),
        ]


async def test_an_administrator_deletes_the_item_of_an_agent_in_no_fleet_audited() -> None:
    async with _world() as world:
        read = await wi_api.get_work_item(world.loose_item, user=world.admin)
        assert read["can_write"] is True
        assert world.loose_item not in await _items(world.admin)
        await wi_api.delete_work_item(world.loose_item, user=world.admin)
        assert await _audited(world) == [("delete", world.admin.id, world.loose_item)]


async def test_state_of_no_fleet_stays_private_and_a_person_gains_nothing() -> None:
    from fastapi import HTTPException

    async with _world() as world:
        await world.give_to_bob()
        for call in (
            wi_api.get_work_item(world.loose_item, user=world.bob),
            wi_api.delete_work_item(world.loose_item, user=world.bob),
            state_api.get_shared_state(world.loose_state, user=world.admin),
            state_api.delete_shared_state(world.loose_state, user=world.admin),
            wi_api.get_work_item(world.fleet_item, user=world.bob),
            state_api.get_shared_state(world.fleet_state, user=world.bob),
        ):
            with pytest.raises(HTTPException) as refused:
                await call
            assert refused.value.status_code == 404
        assert await _items(world.bob) == set()
        assert await _states(world.bob) == set()
        assert await _items(world.alice) == {world.fleet_item, world.loose_item}
        assert await _states(world.alice) == {world.fleet_state, world.loose_state}
