"""The handovers between two connected fleets survive a change of owner, on PostgreSQL (#6651).

* **Kept:** a handover to an agent whose own home fleet lists the holder, or
  the holder's home fleet, as connected.
* **The target's side decides:** a link on the holder's fleet alone keeps
  nothing, so nobody holds on to an agent by connecting to its fleet.
* **Cut with the link:** the link removed, an agent out of its fleet, the
  fleet archived or deleted; active again when the link is back.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import Request
from sqlalchemy import select

from app.api.v1 import fleets as fleets_api
from app.api.v1.schemas.fleet import FleetUpdate
from app.models.agent import Agent
from app.models.fleet import Fleet, FleetMember
from app.services.fleet_transfer import transfer_fleet
from app.services.fleets import add_connected, configured_handover_reach, remove_member
from tests.test_work_item_handed_to_owner_postgres import _fleet, _private_agent
from tests.test_work_item_workspace_scope_postgres import _make_user, _temp_database

pytestmark = pytest.mark.integration


@asynccontextmanager
async def _world() -> AsyncIterator[SimpleNamespace]:
    """Alice's two fleets, an agent each, a handover both ways."""
    async with _temp_database() as sessions, sessions() as session:
        alice = await _make_user(session, email="alice@example.com")
        bob = await _make_user(session, email="bob@example.com")
        lead = await _private_agent(session, alice, name="Lead")
        desk = await _private_agent(session, alice, name="Desk")
        lead.handover_agent_ids = [str(desk.id)]
        desk.handover_agent_ids = [str(lead.id)]
        headquarters = await _fleet(session, alice, lead, name="Headquarters")
        office = await _fleet(session, alice, desk, name="Office")
        for fleet in (headquarters, office):
            for row in (await session.execute(select(FleetMember).where(FleetMember.fleet_id == fleet.id))).scalars():
                row.is_exposed = True
        await session.commit()
        yield SimpleNamespace(
            session=session, alice=alice, bob=bob, lead=lead, desk=desk, headquarters=headquarters, office=office
        )


async def _give_office_to_bob(world: Any) -> None:
    await transfer_fleet(
        world.session,
        actor=world.alice,
        fleet=world.office,
        new_owner_id=str(world.bob.id),
        keep_access=False,
        include_agents=True,
    )
    await world.session.commit()


async def _kept(world: Any) -> set[str]:
    """The handovers a run is granted, by the name of the agent holding them."""
    kept: set[str] = set()
    for agent_id, target_id in ((world.lead.id, world.desk.id), (world.desk.id, world.lead.id)):
        row = await world.session.execute(select(Agent.name, Agent.handover_agent_ids).where(Agent.id == agent_id))
        name, configured = row.one()
        if target_id in await configured_handover_reach(world.session, agent_id, configured):
            kept.add(name)
    return kept


async def test_fleets_that_list_each_other_keep_both_handovers() -> None:
    async with _world() as world:
        await add_connected(world.session, world.office, target_fleet=world.headquarters)
        await add_connected(world.session, world.headquarters, target_fleet=world.office)
        await _give_office_to_bob(world)
        assert await _kept(world) == {"Lead", "Desk"}


async def test_the_fleet_of_the_target_decides_never_the_holders() -> None:
    async with _world() as world:
        await add_connected(world.session, world.headquarters, target_fleet=world.office)
        await _give_office_to_bob(world)
        # Headquarters lists the office: the office's agent still reaches the lead, not the reverse.
        assert await _kept(world) == {"Desk"}


async def test_unconnected_fleets_keep_none() -> None:
    async with _world() as world:
        await _give_office_to_bob(world)
        assert await _kept(world) == set()


async def test_a_connected_agent_keeps_its_handover() -> None:
    async with _world() as world:
        await add_connected(world.session, world.headquarters, agent=world.desk)
        await _give_office_to_bob(world)
        assert await _kept(world) == {"Desk"}


async def test_removing_the_link_cuts_the_handover_and_connecting_again_restores_it() -> None:
    async with _world() as world:
        await _give_office_to_bob(world)
        link = await add_connected(world.session, world.headquarters, target_fleet=world.office)
        assert await _kept(world) == {"Desk"}
        await remove_member(world.session, world.headquarters, link.id)
        assert await _kept(world) == set()


async def test_an_agent_out_of_its_fleet_loses_what_the_link_kept() -> None:
    for leaver, fleet in (("lead", "headquarters"), ("desk", "office")):
        async with _world() as world:
            await add_connected(world.session, world.headquarters, target_fleet=world.office)
            await _give_office_to_bob(world)
            home = await world.session.execute(
                select(FleetMember.id).where(FleetMember.agent_id == getattr(world, leaver).id)
            )
            await remove_member(world.session, getattr(world, fleet), home.scalar_one())
            assert await _kept(world) == set(), leaver


async def test_archiving_or_deleting_the_fleet_cuts_it_through_the_routes() -> None:
    request = Request({"type": "http", "headers": [], "client": None})
    async with _world() as world:
        await add_connected(world.session, world.headquarters, target_fleet=world.office)
        await _give_office_to_bob(world)
        fleet_id = str(world.headquarters.id)
        for archived, expected in ((True, set()), (False, {"Desk"})):
            body = FleetUpdate(is_archived=archived)
            await fleets_api.update_fleet(fleet_id, body, request, user=world.alice, db=world.session)
            assert await _kept(world) == expected
        await fleets_api.delete_fleet(fleet_id, request, user=world.alice, db=world.session)
        assert await world.session.get(Fleet, world.headquarters.id) is None
        assert await _kept(world) == set()
