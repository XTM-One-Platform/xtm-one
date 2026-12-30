# SPDX-License-Identifier: Apache-2.0

"""#7325 on PostgreSQL: detection gap calls in parallel, a slow OpenAEV and a pool smaller than the calls."""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from collections.abc import AsyncIterator
from typing import Any

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker, create_async_engine

import app.models  # noqa: F401 - registers every mapper on Base.metadata
from app.core import pool_share
from app.core.config import settings
from app.models.agent import Agent
from app.models.ctem_case import CtemCase, CtemCaseEvent
from app.models.integration import Integration
from app.models.organization import Organization
from app.models.user import User
from app.services.builtin_tools import build_ctem_case_tools, ctem_cases
from app.services.ctem.cases import openaev_events, view_generation
from app.services.ctem.cases.decision_notes import SCENARIO_KIND
from app.services.ctem.reporting import cases_view
from tests.scratch_database import ALL_TABLES, app_sessions_bound_to, scratch_database

pytestmark = pytest.mark.integration

CALLS, POOL, POOL_TIMEOUT = 20, 5, 8.0
SCENARIO = "11111111-2222-3333-4444-555555555555"
OPENAEV_SECONDS = 0.5


class _World:
    def __init__(self, engine: AsyncEngine, user: uuid.UUID, agent: uuid.UUID, case: uuid.UUID) -> None:
        self.engine, self.user, self.agent, self.case = engine, user, agent, case
        self.sessions = async_sessionmaker(engine, expire_on_commit=False)
        self.reads = 0

    async def propose(self, n: int, **over: Any) -> str:
        _, executor = build_ctem_case_tools(user_id=str(self.user), agent_id=str(self.agent))
        handler = executor.handler("record_ctem_case_detection_gap")
        assert handler is not None
        args = {
            "action": "propose",
            "validation_provider": "openaev",
            "simulation_id": f"copy-{n}",
            "decision_key": f"gap:inj-{n}:host-{n}",
            "inject_id": f"inj-{n}",
            "asset_id": f"host-{n}",
            "technique": "T1059",
            "root_cause": "no_rule",
            "remediation": f"Deploy the drafted rule on host-{n}.",
            **over,
        }
        return str(await handler(**args))

    async def gaps(self) -> int:
        async with self.sessions() as db:
            kind = CtemCaseEvent.kind == cases_view.DETECTION_GAP_KIND
            return int(await db.scalar(select(func.count()).select_from(CtemCaseEvent).where(kind)) or 0)


@pytest.fixture
async def world(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[_World]:
    async with scratch_database("gappool7325", tables=ALL_TABLES, extensions=("vector",)) as db:
        async with db.sessions() as session:
            org = Organization(id=uuid.uuid4(), name="Org", role="primary")
            user = User(email="admin@example.com", full_name="Admin", role="admin")
            session.add_all([org, user])
            await session.flush()
            agent = Agent(name="Desk", slug="desk-7325", user_id=user.id)
            case = CtemCase(
                organization_id=org.id,
                vertical="cyber",
                title="Upgrade the gateway",
                remediation_kind="upgrade",
                keys=["upgrade:gateway"],
                pinned_issues=[],
                state="remediating",
                state_since=func.now(),
                validations=[{"provider": "openaev", "ref": "exercise-A"}],
            )
            openaev = Integration(name="OpenAEV", provider="openaev", status="connected", user_id=user.id)
            session.add_all([agent, case, openaev])
            await session.flush()
            session.add(
                CtemCaseEvent(case_id=case.id, actor="system", kind=SCENARIO_KIND, at=func.now(), to_value=SCENARIO)
            )
            await session.commit()
            ids = (user.id, agent.id, case.id)
        engine = create_async_engine(db.url, pool_size=POOL, max_overflow=0, pool_timeout=POOL_TIMEOUT)
        built = _World(engine, *ids)

        async def scenario(_integration: str, _simulation: str) -> str:
            """OpenAEV as the platform reads it: its credential first, on a connection of its own."""
            async with built.sessions() as own:
                await own.execute(text("SELECT 1"))
            built.reads += 1
            await asyncio.sleep(OPENAEV_SECONDS)
            return SCENARIO

        async def viewer(*_a: Any, **_k: Any) -> Any:
            return cases_view.ViewerView()

        async def acts(*_a: Any, **_k: Any) -> bool:
            return True

        async def no_redis(*_a: Any, **_k: Any) -> None:
            return None

        def rendering(row: Any, *_a: Any, **_k: Any) -> dict[str, Any]:
            return {"id": str(row.id), "assets": []}

        monkeypatch.setattr(openaev_events, "simulation_scenario", scenario)
        monkeypatch.setattr(view_generation, "redis", no_redis)
        # What a person sees of a case is not the subject: they see it and may act on it.
        monkeypatch.setattr(cases_view, "viewer_view", viewer)
        monkeypatch.setattr(cases_view, "hydrate", rendering)
        monkeypatch.setattr(cases_view, "acts_on_case", acts)
        monkeypatch.setattr(settings, "db_pool_size", POOL)
        monkeypatch.setattr(settings, "db_max_overflow", 0)
        monkeypatch.setattr(ctem_cases, "_GAP_CALLS", pool_share.PoolShare())
        try:
            with app_sessions_bound_to(engine):
                yield built
        finally:
            await engine.dispose()


@pytest.mark.parametrize("named", [False, True])
async def test_twenty_parallel_calls_with_a_slow_openaev_all_complete(world: _World, named: bool) -> None:
    case = {"case_id": str(world.case)} if named else {}
    started = time.monotonic()
    said = await asyncio.gather(*(world.propose(n, **case) for n in range(CALLS)))
    seconds = time.monotonic() - started
    answers = [json.loads(one) for one in said]
    assert {one["case_id"] for one in answers} == {str(world.case)}
    assert all(one["decision_item_id"] for one in answers)
    assert world.reads == CALLS and await world.gaps() == CALLS
    # The outside reads overlap: a call waiting on OpenAEV keeps neither a connection nor its turn.
    assert seconds < CALLS * OPENAEV_SECONDS + POOL_TIMEOUT
    assert world.engine.pool.checkedout() == 0  # type: ignore[attr-defined]


async def test_without_openaev_the_calls_complete_with_no_outside_read(world: _World) -> None:
    async with world.sessions() as db:
        for row in (await db.execute(select(Integration))).scalars():
            row.status = "disconnected"
        await db.commit()
    said = await asyncio.gather(*(world.propose(n) for n in range(CALLS)))
    assert all(one.startswith("No case: this simulation validates no CTEM case") for one in said)
    assert world.reads == 0


async def test_a_turn_is_given_up_outside_and_given_back_on_an_error(world: _World) -> None:
    share = pool_share.PoolShare()
    slots = share._of_this_loop()
    with pytest.raises(RuntimeError):
        async with share.turn() as turn, world.sessions() as db:
            await db.execute(text("SELECT 1"))
            assert slots.locked() and world.engine.pool.checkedout() == 1  # type: ignore[attr-defined]
            async with turn.away(db):
                assert not slots.locked() and world.engine.pool.checkedout() == 0  # type: ignore[attr-defined]
                raise RuntimeError("OpenAEV")
    assert not slots.locked()
    async with share.turn():
        assert slots.locked()
    assert not slots.locked()
