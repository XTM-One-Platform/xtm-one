# SPDX-License-Identifier: Apache-2.0

"""#4377 on PostgreSQL: the cases that own a scenario, the close of a copy's gap item, the upgrade sweep."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

import app.models  # noqa: F401 - registers every mapper on Base.metadata
from app.models.ctem_case import CtemCase, CtemCaseEvent
from app.models.organization import Organization
from app.models.user import User
from app.models.work_item import WorkItem
from app.services.ctem.cases import case_delete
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


def _gap(user: uuid.UUID, simulation: str, **payload: Any) -> WorkItem:
    return WorkItem(
        user_id=user,
        title=f"Detection gap {simulation}",
        correlation_key=f"{copy_sim.GAP_PREFIX}inj-{simulation}:host-1",
        status="open",
        needs_human=True,
        payload={"simulation_id": simulation, **payload},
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


async def test_closing_the_case_cancels_the_gap_item_of_its_copy() -> None:
    async with _database() as sessions:
        async with sessions() as session:
            world = await _world(session)
            item = _gap(world["user"], "exercise-copy", ctem_case_id=str(world["live"]))
            session.add(item)
            await session.commit()
            item_id = item.id
        async with sessions() as session:
            case = await session.get(CtemCase, world["live"])
            items, _timers = await case_delete.cancel_case_work(
                session, case, item_result="closed", timer_outcome="closed", now=NOW
            )
            await session.commit()
        assert [i.id for i in items] == [item_id]


async def test_the_upgrade_sweep_cancels_the_copies_of_a_closed_case_once() -> None:
    async with _database() as sessions:
        async with sessions() as session:
            world = await _world(session)
            session.add_all(
                [
                    _gap(world["user"], "exercise-copy-of-resolved"),
                    _gap(world["user"], "exercise-copy-of-live"),
                    _gap(world["user"], "exercise-unrelated"),
                ]
            )
            await session.commit()
        scenarios = {"exercise-copy-of-resolved": SCENARIO, "exercise-copy-of-live": OTHER_SCENARIO}

        async def _reader(simulation: str) -> str | None:
            return scenarios.get(simulation)

        async with sessions() as session:
            out = await copy_sim.sweep_copy_gap_items(session, reader=_reader, now=NOW)
            await session.commit()
        assert out == {"items": 3, "simulations": 3, "cancelled": 1, "unread": 1, "skipped": 0}
        assert not copy_sim.sweep_complete(out)
        async with sessions() as session:
            rows = {r.payload["simulation_id"]: r for r in (await session.execute(select(WorkItem))).scalars()}
        swept = rows["exercise-copy-of-resolved"]
        assert swept.status == "cancelled" and swept.needs_human is False
        assert str(world["resolved"]) in (swept.result or "")
        assert swept.payload["ctem_case_id"] == str(world["resolved"])
        assert rows["exercise-copy-of-live"].status == "open"
        assert rows["exercise-unrelated"].status == "open"
        async with sessions() as session:
            again = await copy_sim.sweep_copy_gap_items(session, reader=_reader, now=NOW)
            await session.commit()
        assert again["cancelled"] == 0
