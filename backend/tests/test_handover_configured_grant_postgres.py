"""A configured handover is the grant to its peer (#1967).

Person P may open agent A, not agent B; A holds a consult handover to B.
P's turn with A loads B as a peer (consult_agent reaches it) while A's owner
reaches B, the same filter that keeps P from opening B anywhere else is
unchanged, and a non-exposed member of another fleet stays out of reach.
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from app.services.fleets import (configured_handover_reach,
                                 deprecated_handover_targets,
                                 handover_peer_clause,
                                 refresh_deprecated_handovers)
from sqlalchemy import select
from tests.test_work_item_handed_to_owner_postgres import (_fleet,
                                                           _private_agent)
from tests.test_work_item_workspace_scope_postgres import (_make_user,
                                                           _temp_database)

pytestmark = pytest.mark.integration


async def _peers(session: Any, source: Any, person: Any) -> set[uuid.UUID]:
    from app.models.agent import Agent

    granted = await configured_handover_reach(session, source.id, source.handover_agent_ids)
    rows = await session.execute(
        select(Agent.id).where(
            Agent.id.in_([uuid.UUID(h) for h in source.handover_agent_ids]),
            handover_peer_clause(person.id, [], granted),
        )
    )
    return set(rows.scalars().all())


async def _visible(session: Any, agent_id: uuid.UUID, person: Any) -> bool:
    from app.api.v1.helpers import user_visible_filter
    from app.models.agent import Agent

    row = await session.execute(select(Agent.id).where(Agent.id == agent_id, user_visible_filter(Agent, person.id, [])))
    return row.scalar_one_or_none() is not None


@pytest.mark.asyncio
async def test_a_configured_peer_is_loaded_for_a_person_who_cannot_open_it() -> None:
    async with _temp_database() as sessions, sessions() as session:
        person = await _make_user(session, email="p@example.com")
        holder = await _make_user(session, email="b-owner@example.com")
        # The holder configured A's handover to B, then shared A with P.
        source = await _private_agent(session, holder, name="Agent A", shared_with=[person])
        peer = await _private_agent(session, holder, name="Agent B")
        stranger = await _private_agent(session, holder, name="Agent C")
        source.handover_agent_ids = [str(peer.id)]
        source.handover_types = {str(peer.id): "consult"}
        await session.commit()

        loaded = await _peers(session, source, person)
        # P still cannot open B, nor any agent no handover names.
        opens_peer = await _visible(session, peer.id, person)
        opens_stranger = await _visible(session, stranger.id, person)

    assert loaded == {peer.id}
    assert not opens_peer
    assert not opens_stranger


@pytest.mark.asyncio
async def test_a_handover_its_holders_owner_cannot_open_grants_nothing() -> None:
    """The handover lends what the agent's owner holds: once access is judged
    and the owner no longer reaches the peer, the handover is deprecated, the
    configuration stays and grants nothing."""
    async with _temp_database() as sessions, sessions() as session:
        person = await _make_user(session, email="p4@example.com")
        peer_owner = await _make_user(session, email="b4-owner@example.com")
        source = await _private_agent(session, person, name="Agent A4")
        peer = await _private_agent(session, peer_owner, name="Agent B4")
        source.handover_agent_ids = [str(peer.id)]
        source.handover_types = {str(peer.id): "consult"}
        # Nothing judged yet: the stored list deprecates nothing.
        await session.commit()
        before = await _peers(session, source, person)

        await refresh_deprecated_handovers(session, holder_ids=[source.id])
        await session.commit()
        loaded = await _peers(session, source, person)
        deprecated = source.deprecated_handover_agent_ids

    assert before == {peer.id}
    assert deprecated == [str(peer.id)]
    assert loaded == set()


@pytest.mark.asyncio
async def test_without_the_handover_nothing_is_granted() -> None:
    async with _temp_database() as sessions, sessions() as session:
        person = await _make_user(session, email="p2@example.com")
        source = await _private_agent(session, person, name="Agent A2")
        source.handover_agent_ids = []
        await session.commit()

        granted = await configured_handover_reach(session, source.id, source.handover_agent_ids)

    assert granted == set()


@pytest.mark.asyncio
async def test_a_non_exposed_member_of_another_fleet_is_not_granted() -> None:
    from app.models.fleet import FLEET_ROLE_MEMBER, FleetMember

    async with _temp_database() as sessions, sessions() as session:
        person = await _make_user(session, email="p3@example.com")
        holder = await _make_user(session, email="fleet3@example.com")
        source = await _private_agent(session, holder, name="Agent A3", shared_with=[person])
        orchestrator = await _private_agent(session, holder, name="Orchestrator")
        hidden = await _private_agent(session, holder, name="Hidden")
        fleet = await _fleet(session, holder, orchestrator, name="Other")
        fleet.orchestrator_agent_id = orchestrator.id
        session.add(FleetMember(id=uuid.uuid4(), fleet_id=fleet.id, agent_id=hidden.id, role=FLEET_ROLE_MEMBER))
        source.handover_agent_ids = [str(orchestrator.id), str(hidden.id)]
        await session.commit()

        loaded = await _peers(session, source, person)
        lapsed = await deprecated_handover_targets(session, source, holder.id)

    assert loaded == {orchestrator.id}
    # The agent page flags the refused one.
    assert lapsed == [{"id": str(hidden.id), "name": "Hidden", "reason": "not_exposed", "reached": True}]


@pytest.mark.asyncio
async def test_a_sandbox_copy_holds_what_its_source_holds() -> None:
    """A Platform Health copy has no owner: its handover to its source owner's
    personal agent is judged by that source, so the copy offers the same peer."""
    from datetime import UTC, datetime, timedelta

    from app.models.agent import Agent
    from app.models.sandbox_copy import SOURCE_AGENT, SandboxCopy

    async with _temp_database() as sessions, sessions() as session:
        person = await _make_user(session, email="p5@example.com")
        holder = await _make_user(session, email="b5-owner@example.com")
        source = await _private_agent(session, holder, name="Agent A5", shared_with=[person])
        peer = await _private_agent(session, holder, name="Agent B5")
        copy = Agent(
            id=uuid.uuid4(),
            name="Sandbox of Agent A5",
            user_id=None,
            is_sandbox=True,
            handover_agent_ids=[str(peer.id)],
            handover_types={str(peer.id): "consult"},
        )
        session.add(copy)
        await session.flush()
        session.add(
            SandboxCopy(
                id=uuid.uuid4(),
                source_type=SOURCE_AGENT,
                source_id=source.id,
                copy_agent_id=copy.id,
                expires_at=datetime.now(UTC) + timedelta(days=1),
            )
        )
        await session.commit()

        held = await configured_handover_reach(session, copy.id, copy.handover_agent_ids)
        loaded = await _peers(session, copy, person)

        # Its source's deprecated handover is the copy's too.
        source.deprecated_handover_agent_ids = [str(peer.id)]
        await session.commit()
        deprecated_with_source = await configured_handover_reach(session, copy.id, copy.handover_agent_ids)
        source.deprecated_handover_agent_ids = None
        await session.commit()

        # Without the copy row the copy is judged as an agent with no owner.
        await session.execute(SandboxCopy.__table__.delete())
        await session.commit()
        orphan = await configured_handover_reach(session, copy.id, copy.handover_agent_ids)

    assert held == {peer.id}
    assert loaded == {peer.id}
    assert deprecated_with_source == set()
    assert orphan == set()
