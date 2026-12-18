"""Fleet and agent ownership transfer on PostgreSQL.

* **Fleet:** the owner gives the fleet away; the home members they own move
  with it and their assignments follow; a member someone else owns stays; the
  slug is free among the new owner's fleets; a workspace the new owner cannot
  open is named in a warning, never shared behind anyone's back.
* **Keep access:** the former owner keeps a ``config`` grant on the fleet and
  on every agent that moved; a grant naming the new owner is dropped.
* **Who:** a ``config`` grantee manages the fleet but may not give it away; a
  built-in fleet is refused.
* **Agent:** the agent transfer alone, its assignments with it; the agent page
  (``GET /agents/{id}``) serves ``can_transfer`` to its owner and an
  administrator, never to a ``config`` grantee.
* **Stale grant:** without kept access, a grant already naming the former
  owner (left from before they owned it) is dropped too.
* **Together:** a handover between two members that move together survives a
  transfer without kept access.
* **Slug:** picking a fleet slug holds the owner's slug lock until commit, so
  two fleets given to one owner at once never pick the same slug.
"""

from __future__ import annotations

import re
import uuid
from contextlib import asynccontextmanager

import pytest
from fastapi import HTTPException
from sqlalchemy import select, text

import app.models  # noqa: F401 - registers every table on Base.metadata
from app.api.v1 import agents as agents_api
from app.api.v1.agents import transfer_agent_owner
from app.models.agent import Agent
from app.models.assignment import Assignment
from app.models.fleet import Fleet
from app.models.user import User
from app.services.builtin_tools.fleets import build_fleet_tools
from app.services.fleet_transfer import transfer_fleet
from app.services.fleets import _fleet_slug_lock_key, unique_fleet_slug
from tests.scratch_database import ALL_TABLES, scratch_database

pytestmark = pytest.mark.integration


@asynccontextmanager
async def _database():
    async with (
        scratch_database(
            "fleettransfer", tables=ALL_TABLES, extensions=("vector",), skip_without_extensions=True
        ) as db,
        db.sessions() as session,
    ):
        yield session


async def _user(session, name: str) -> User:
    user = User(
        id=uuid.uuid4(),
        email=f"{name}-{uuid.uuid4().hex[:6]}@example.com",
        full_name=name,
        hashed_password="x",
        role="user",
    )
    session.add(user)
    await session.flush()
    return user


async def _agent(session, owner: User, name: str, **fields) -> Agent:
    agent = Agent(
        id=uuid.uuid4(),
        user_id=owner.id,
        name=name,
        slug=f"{name.lower()}-{uuid.uuid4().hex[:6]}",
        persona=f"You are {name}.",
        **fields,
    )
    session.add(agent)
    await session.flush()
    return agent


async def _fleet(session, owner: User, members: list[Agent], name: str = "Office") -> Fleet:
    _defs, executor = build_fleet_tools(str(owner.id))
    answer = await executor.handler("create_fleet")(
        name=name,
        orchestrator_agent_id=str(members[0].id),
        member_agent_ids=[str(a.id) for a in members[1:]],
    )
    fleet_id = re.search(r"ID: `([0-9a-f-]{36})`", answer).group(1)  # type: ignore[union-attr]
    fleet = await session.get(Fleet, uuid.UUID(fleet_id))
    await session.refresh(fleet)
    return fleet


async def _assignment(session, agent: Agent) -> Assignment:
    row = Assignment(
        agent_id=agent.id, user_id=agent.user_id, name="Daily", trigger_type="manual", prompt="go", enabled=True
    )
    session.add(row)
    await session.flush()
    return row


async def test_the_owner_gives_a_fleet_away_with_the_agents_they_own() -> None:
    async with _database() as session:
        alice = await _user(session, "alice")
        bob = await _user(session, "bob")
        carol = await _user(session, "carol")
        lead = await _agent(session, alice, "Lead")
        dev = await _agent(session, alice, "Dev")
        # Carol shares her agent with Alice, who puts it in her fleet.
        guest = await _agent(
            session, carol, "Guest", shared_user_ids=[str(alice.id)], shared_user_permissions={str(alice.id): "config"}
        )
        await _assignment(session, lead)
        await _assignment(session, dev)
        await session.commit()
        fleet = await _fleet(session, alice, [lead, dev, guest])
        # Bob already owns a fleet of the same slug.
        bob_lead = await _agent(session, bob, "BobLead")
        await session.commit()
        bob_fleet = await _fleet(session, bob, [bob_lead])
        assert bob_fleet.slug == fleet.slug
        # Bob held a grant on Alice's fleet: it confers nothing once he owns it.
        fleet.shared_user_ids = [str(bob.id)]
        fleet.shared_user_permissions = {str(bob.id): "read_only"}
        await session.commit()

        result = await transfer_fleet(
            session,
            actor=alice,
            fleet=fleet,
            new_owner_id=str(bob.id),
            keep_access=True,
            include_agents=True,
        )
        await session.commit()

        assert result.transferred is True
        assert sorted(result.agents_transferred) == ["Dev", "Lead"]
        assert result.agents_kept == ["Guest"]
        await session.refresh(fleet)
        assert fleet.user_id == bob.id
        assert fleet.slug != bob_fleet.slug
        # The former owner keeps an edit grant; the new owner's grant is gone.
        assert fleet.shared_user_ids == [str(alice.id)]
        assert fleet.shared_user_permissions == {str(alice.id): "config"}
        for agent in (lead, dev):
            await session.refresh(agent)
            assert agent.user_id == bob.id
            assert agent.shared_user_permissions == {str(alice.id): "config"}
        await session.refresh(guest)
        assert guest.user_id == carol.id
        owners = (
            (await session.execute(select(Assignment.user_id).where(Assignment.agent_id.in_([lead.id, dev.id]))))
            .scalars()
            .all()
        )
        assert set(owners) == {bob.id}
        # The fleet's workspace was created for Alice: Bob is told, nothing is shared.
        assert len(result.warnings) == 1
        assert "cannot open the workspace" in result.warnings[0]


async def test_without_keep_access_the_former_owner_has_no_grant_and_agents_can_stay() -> None:
    async with _database() as session:
        alice = await _user(session, "alice")
        bob = await _user(session, "bob")
        lead = await _agent(session, alice, "Lead")
        await session.commit()
        fleet = await _fleet(session, alice, [lead])

        result = await transfer_fleet(
            session,
            actor=alice,
            fleet=fleet,
            new_owner_id=str(bob.id),
            keep_access=False,
            include_agents=False,
        )
        await session.commit()

        assert result.agents_transferred == []
        assert result.agents_kept == ["Lead"]
        await session.refresh(fleet)
        await session.refresh(lead)
        assert fleet.user_id == bob.id
        assert not fleet.shared_user_ids
        assert lead.user_id == alice.id


async def test_a_config_grantee_may_not_give_the_fleet_away() -> None:
    async with _database() as session:
        alice = await _user(session, "alice")
        bob = await _user(session, "bob")
        carol = await _user(session, "carol")
        lead = await _agent(session, alice, "Lead")
        await session.commit()
        fleet = await _fleet(session, alice, [lead])
        fleet.shared_user_ids = [str(bob.id)]
        fleet.shared_user_permissions = {str(bob.id): "config"}
        await session.commit()

        with pytest.raises(HTTPException) as exc:
            await transfer_fleet(
                session,
                actor=bob,
                fleet=fleet,
                new_owner_id=str(carol.id),
                keep_access=False,
                include_agents=True,
            )
        assert exc.value.status_code == 403
        await session.rollback()
        await session.refresh(fleet)
        assert fleet.user_id == alice.id


async def test_a_builtin_fleet_is_refused() -> None:
    async with _database() as session:
        alice = await _user(session, "alice")
        bob = await _user(session, "bob")
        lead = await _agent(session, alice, "Lead")
        await session.commit()
        fleet = await _fleet(session, alice, [lead])
        fleet.is_builtin = True
        await session.commit()

        with pytest.raises(HTTPException) as exc:
            await transfer_fleet(
                session,
                actor=alice,
                fleet=fleet,
                new_owner_id=str(bob.id),
                keep_access=False,
                include_agents=True,
            )
        assert exc.value.status_code == 403
        assert "Fork it" in exc.value.detail


async def test_an_agent_transfer_moves_its_assignments() -> None:
    async with _database() as session:
        alice = await _user(session, "alice")
        bob = await _user(session, "bob")
        agent = await _agent(session, alice, "Solo")
        assignment = await _assignment(session, agent)
        await session.commit()

        moved = await transfer_agent_owner(
            session, actor=alice, agent=agent, new_owner_id=str(bob.id), keep_access=False
        )
        await session.commit()

        assert moved is True
        await session.refresh(agent)
        await session.refresh(assignment)
        assert agent.user_id == bob.id
        assert assignment.user_id == bob.id
        assert not agent.shared_user_ids
        # Giving it to its current owner is a no-op.
        again = await transfer_agent_owner(session, actor=bob, agent=agent, new_owner_id=str(bob.id), keep_access=False)
        assert again is False


async def test_a_handover_between_members_that_move_together_survives() -> None:
    async with _database() as session:
        alice = await _user(session, "alice")
        bob = await _user(session, "bob")
        # "Dev" moves before "Lead" (by name): Lead's handover to Dev must not be
        # dropped while Lead still belongs to Alice.
        dev = await _agent(session, alice, "Dev")
        lead = await _agent(
            session, alice, "Lead", handover_agent_ids=[str(dev.id)], handover_types={str(dev.id): "delegate"}
        )
        await session.commit()
        fleet = await _fleet(session, alice, [lead, dev])

        result = await transfer_fleet(
            session, actor=alice, fleet=fleet, new_owner_id=str(bob.id), keep_access=False, include_agents=True
        )
        await session.commit()

        assert sorted(result.agents_transferred) == ["Dev", "Lead"]
        await session.refresh(lead)
        assert lead.user_id == bob.id
        assert lead.handover_agent_ids == [str(dev.id)]
        assert lead.handover_types == {str(dev.id): "delegate"}


async def test_the_agent_page_serves_can_transfer_to_its_owner_and_an_admin_only() -> None:
    async with _database() as session:
        alice = await _user(session, "alice")
        carol = await _user(session, "carol")
        admin = await _user(session, "admin")
        admin.role = "admin"
        agent = await _agent(
            session, alice, "Lead", shared_user_ids=[str(carol.id)], shared_user_permissions={str(carol.id): "config"}
        )
        await session.commit()

        async def served(user: User) -> bool:
            response = await agents_api.get_agent(agent_id=str(agent.id), user=user, db=session)
            assert response.can_manage is True
            return response.can_transfer

        assert await served(alice) is True
        assert await served(admin) is True
        assert await served(carol) is False


async def test_picking_a_fleet_slug_holds_the_owners_slug_lock_until_commit() -> None:
    async with (
        scratch_database("fleetslug", tables=ALL_TABLES, extensions=("vector",), skip_without_extensions=True) as db,
        db.sessions() as first,
        db.sessions() as second,
    ):
        bob = await _user(first, "bob")
        await first.commit()
        key = _fleet_slug_lock_key(bob.id)
        try_lock = text("SELECT pg_try_advisory_xact_lock(CAST(:key AS bigint))")

        assert await unique_fleet_slug(first, bob.id, "Office") == "office"
        # A second request picking a slug for Bob waits for the first to commit.
        assert (await second.execute(try_lock, {"key": key})).scalar_one() is False
        await first.commit()
        assert (await second.execute(try_lock, {"key": key})).scalar_one() is True
        await second.rollback()


async def test_without_keep_access_a_stale_grant_of_the_former_owner_is_dropped() -> None:
    async with _database() as session:
        alice = await _user(session, "alice")
        bob = await _user(session, "bob")
        carol = await _user(session, "carol")
        lead = await _agent(session, alice, "Lead")
        await session.commit()
        fleet = await _fleet(session, alice, [lead])
        # A grant naming Alice, left from before she owned the fleet, and Carol's.
        fleet.shared_user_ids = [str(alice.id), str(carol.id)]
        fleet.shared_user_permissions = {str(alice.id): "config", str(carol.id): "read_only"}
        await session.commit()

        await transfer_fleet(
            session, actor=alice, fleet=fleet, new_owner_id=str(bob.id), keep_access=False, include_agents=False
        )
        await session.commit()

        await session.refresh(fleet)
        assert fleet.user_id == bob.id
        assert fleet.shared_user_ids == [str(carol.id)]
        assert fleet.shared_user_permissions == {str(carol.id): "read_only"}
