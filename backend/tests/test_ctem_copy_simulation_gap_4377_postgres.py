# SPDX-License-Identifier: Apache-2.0

"""#4377 on PostgreSQL: the cases that own a scenario, the close of a copy's gap item, the upgrade sweep."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker

import app.models  # noqa: F401 - registers every mapper on Base.metadata
from app.models.ctem_case import CtemCase, CtemCaseEvent
from app.models.organization import Organization
from app.models.user import User
from app.services.ctem.cases.decision_notes import SCENARIO_KIND
from app.services.ctem.validation import copy_simulation as copy_sim
from tests.scratch_database import ALL_TABLES, scratch_database

pytestmark = pytest.mark.integration

NOW = datetime(2026, 12, 8, 22, 0, tzinfo=UTC)
SCENARIO = "11111111-2222-3333-4444-555555555555"
OTHER_SCENARIO = "66666666-7777-8888-9999-000000000000"


@asynccontextmanager
async def _database() -> AsyncIterator[async_sessionmaker]:
    async with scratch_database("ctemcopysimulation", tables=ALL_TABLES, extensions=("vector",)) as db:
        yield db.sessions


def _case(org: uuid.UUID, title: str, state: str) -> CtemCase:
    return CtemCase(
        organization_id=org,
        vertical="cyber",
        title=title,
        remediation_kind="upgrade",
        keys=[f"upgrade:{title}"],
        pinned_issues=[],
        state=state,
        state_since=NOW,
        validations=[{"provider": "openaev", "ref": f"exercise-{title}"}],
    )


def _ran(case: CtemCase, scenario: str) -> CtemCaseEvent:
    return CtemCaseEvent(
        case_id=case.id, actor="system", kind=SCENARIO_KIND, at=NOW - timedelta(days=2), to_value=scenario
    )


async def _world(session: Any) -> dict[str, Any]:
    org = Organization(id=uuid.uuid4(), name="Org", role="primary")
    user = User(
        id=uuid.uuid4(),
        email=f"admin-{uuid.uuid4().hex[:8]}@test.local",
        full_name="Admin",
        hashed_password="x",
        role="admin",
    )
    session.add_all([org, user])
    await session.flush()
    resolved = _case(org.id, "resolved", "resolved")
    live = _case(org.id, "live", "remediating")
    session.add_all([resolved, live])
    await session.flush()
    session.add_all([_ran(resolved, SCENARIO), _ran(live, OTHER_SCENARIO)])
    await session.flush()
    return {"org": org.id, "user": user.id, "resolved": resolved.id, "live": live.id}


async def test_the_owners_of_a_scenario_are_the_cases_that_ran_it() -> None:
    async with _database() as sessions:
        async with sessions() as session:
            world = await _world(session)
            await session.commit()
        async with sessions() as session:
            assert await copy_sim.scenario_owners(session, SCENARIO) == [(world["resolved"], "resolved")]
            assert await copy_sim.scenario_owners(session, OTHER_SCENARIO, organization_id=world["org"]) == [
                (world["live"], "remediating")
            ]
            assert await copy_sim.scenario_owners(session, SCENARIO, organization_id=uuid.uuid4()) == []
            assert await copy_sim.scenario_owners(session, "unknown") == []
