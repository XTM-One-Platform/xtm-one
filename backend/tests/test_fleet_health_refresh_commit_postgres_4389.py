"""The boot backfill commits the seeded fleet health listeners it refreshes (#4389).

Against a scratch PostgreSQL: a fleet seeded before an upgrade keeps stale
prompts on its "Fleet health answered" and "Overdue work items" rows and the
pre-#3085 trigger on the latter. The backfill, with nothing else to grant or
create, rewrites them and commits, so a new session reads the current
builders; a second start with nothing stale changes nothing.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import app.models  # noqa: F401 - registers every mapper on Base.metadata
import pytest
from app.models.agent import Agent
from app.models.assignment import Assignment
from app.models.fleet import Fleet, FleetMember
from app.models.user import User
from app.services.fleets import (FLEET_HEALTH_ANSWERED_NAME,
                                 FLEET_HEALTH_CHECK_NAME, FLEET_PAST_DUE_NAME,
                                 backfill_fleet_health_advisory,
                                 fleet_health_answered_prompt,
                                 fleet_health_check_prompt,
                                 fleet_past_due_prompt, fleet_past_due_trigger)
from app.services.workspaces import create_workspace
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from tests.scratch_database import ALL_TABLES, scratch_database

pytestmark = pytest.mark.integration


@asynccontextmanager
async def _temp_database() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    async with scratch_database("fhrefresh", tables=ALL_TABLES, extensions=("vector",)) as db:
        yield db.sessions


async def _seeded_fleet(session: AsyncSession) -> tuple[uuid.UUID, uuid.UUID]:
    owner = User(id=uuid.uuid4(), email=f"o-{uuid.uuid4().hex[:8]}@test.local", full_name="owner", hashed_password="x")
    session.add(owner)
    await session.commit()
    workspace = await create_workspace(session, user_id=owner.id, name="ops home")
    lead = Agent(id=uuid.uuid4(), name="ops lead", user_id=owner.id)
    session.add(lead)
    await session.flush()
    fleet = Fleet(user_id=owner.id, slug="ops", name="ops", workspace_id=workspace.id, orchestrator_agent_id=lead.id)
    session.add(fleet)
    await session.flush()
    session.add(FleetMember(fleet_id=fleet.id, agent_id=lead.id, role="member"))
    await session.commit()
    return fleet.id, lead.id


async def _row(session: AsyncSession, agent_id: uuid.UUID, name: str) -> Assignment:
    rows = await session.execute(select(Assignment).where(Assignment.agent_id == agent_id, Assignment.name == name))
    (row,) = rows.scalars().all()
    return row


@pytest.mark.asyncio
async def test_a_refreshed_listener_prompt_and_trigger_reach_the_database() -> None:
    async with _temp_database() as sessions:
        async with sessions() as session:
            fleet_id, lead_id = await _seeded_fleet(session)
            # The first start seeds the check and both listeners.
            assert await backfill_fleet_health_advisory(session) >= 1

        # A fleet created before the upgrade: stale prompts and the pre-#3085 trigger.
        async with sessions() as session:
            answered = await _row(session, lead_id, FLEET_HEALTH_ANSWERED_NAME)
            overdue = await _row(session, lead_id, FLEET_PAST_DUE_NAME)
            answered.prompt = "stale answered prompt"
            overdue.prompt = "stale overdue prompt"
            overdue.trigger_config = {k: v for k, v in fleet_past_due_trigger().items() if k != "filter"}
            await session.commit()

        # The upgrade boot: nothing to grant or create, only the stale rows.
        async with sessions() as session:
            assert await backfill_fleet_health_advisory(session) == 1

        async with sessions() as session:
            fleet = await session.get(Fleet, fleet_id)
            assert fleet is not None
            answered = await _row(session, lead_id, FLEET_HEALTH_ANSWERED_NAME)
            overdue = await _row(session, lead_id, FLEET_PAST_DUE_NAME)
            check = await _row(session, lead_id, FLEET_HEALTH_CHECK_NAME)
            assert answered.prompt == fleet_health_answered_prompt(fleet)
            assert overdue.prompt == fleet_past_due_prompt(fleet)
            assert overdue.trigger_config == fleet_past_due_trigger()
            assert check.prompt == fleet_health_check_prompt(fleet)

        # A second start with nothing stale changes nothing.
        async with sessions() as session:
            assert await backfill_fleet_health_advisory(session) == 0
