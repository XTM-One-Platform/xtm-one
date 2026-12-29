"""#4379: a case merge cancels the merged-away case's open work items, decision cards and timers.

Before the fix ``case_merge.merge_cases`` deleted the source case and left its gate
(a ``needs_human`` decision card), its loop item, the advisory waiting on that loop item and
its armed timers open, pointing at a case ``get_ctem_case`` answers "merged into". The merge
now ends them through ``ctem_case_delete.cancel_case_work`` with a result naming the survivor;
the boot cleanup ends the ones a merge left before the fix, once.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker

import app.models  # noqa: F401 - registers every mapper on Base.metadata
from app.models.agent import Agent
from app.models.ctem_case import CtemCase, CtemCaseEvent
from app.models.organization import Organization
from app.models.platform_timer import PlatformTimer
from app.models.user import User
from app.models.work_item import WorkItem
from app.services.ctem.cases import case_merge
from app.services.ctem.cases import cases_store as store
from tests.scratch_database import ALL_TABLES, scratch_database

pytestmark = pytest.mark.integration

NOW = datetime(2026, 12, 8, 22, 0, tzinfo=UTC)


@asynccontextmanager
async def _database() -> AsyncIterator[async_sessionmaker[Any]]:
    async with scratch_database("ctemmergework", tables=ALL_TABLES, extensions=("vector",)) as db:
        yield db.sessions


def _case(org_id: uuid.UUID, title: str, key: str) -> CtemCase:
    return CtemCase(
        organization_id=org_id,
        vertical="cyber",
        title=title,
        remediation_kind="upgrade",
        keys=[key],
        pinned_issues=[],
        state="new",
        state_since=NOW,
    )


async def _world(session: Any, *, held: bool = False) -> dict[str, Any]:
    org = Organization(id=uuid.uuid4(), name="Org", role="primary")
    admin = User(
        id=uuid.uuid4(),
        email=f"admin-{uuid.uuid4().hex[:8]}@test.local",
        full_name="Admin",
        hashed_password="x",
        role="admin",
    )
    session.add_all([org, admin])
    await session.flush()
    agent = Agent(id=uuid.uuid4(), name="Loop", user_id=admin.id)
    source, target = (
        _case(org.id, "Upgrade Tomcat", "upgrade:apache/tomcat@9"),
        _case(org.id, "Upgrade Tomcat again", "upgrade:-/tomcat@latest"),
    )
    session.add_all([agent, source, target])
    await session.flush()
    gate = WorkItem(
        user_id=admin.id,
        title="gate",
        correlation_key=f"ctem:remediation:{source.id}",
        status="blocked",
        needs_human=True,
    )
    loop_item = WorkItem(
        user_id=admin.id,
        title="loop",
        correlation_key=f"ctem-loop:case:{source.id}",
        status="in_progress" if held else "open",
        claimed_by_run_id=uuid.uuid4() if held else None,
    )
    session.add_all([gate, loop_item])
    await session.flush()
    advisory = WorkItem(
        user_id=admin.id,
        title="past due",
        correlation_key=f"fleet-health:past-due:{loop_item.id}",
        status="blocked",
        blocked_on=[str(loop_item.id)],
    )
    kept = WorkItem(user_id=admin.id, title="survivor's", correlation_key=f"ctem:review:{target.id}", status="open")
    timer = PlatformTimer(
        user_id=admin.id, agent_id=agent.id, correlation_key=f"ctem-loop-reminder:{source.id}", due_at=NOW
    )
    kept_timer = PlatformTimer(
        user_id=admin.id, agent_id=agent.id, correlation_key=f"ctem-loop-reminder:{target.id}", due_at=NOW
    )
    session.add_all([advisory, kept, timer, kept_timer])
    await session.commit()
    return {
        "org": org.id,
        "source": source.id,
        "target": target.id,
        "gate": gate.id,
        "loop": loop_item.id,
        "advisory": advisory.id,
        "kept": kept.id,
        "timer": timer.id,
        "kept_timer": kept_timer.id,
    }


async def _merge(session: Any, world: dict[str, Any], *, actor_kind: str) -> None:
    await case_merge.merge_cases(
        session,
        organization_id=world["org"],
        vertical="cyber",
        target_id=world["target"],
        source_ids=[world["source"]],
        actor="someone",
        now=NOW,
        actor_kind=actor_kind,
    )
    await session.commit()


async def test_a_merge_ends_the_merged_away_cases_items_advisory_and_timer() -> None:
    async with _database() as sessions:
        async with sessions() as session:
            world = await _world(session)
            await _merge(session, world, actor_kind="user")
        async with sessions() as session:
            for name in ("gate", "loop", "advisory"):
                item = await session.get(WorkItem, world[name])
                assert item is not None and item.status == "cancelled", name
                assert item.needs_human is False
                assert f"merged into {world['target']}" in (item.result or "")
            timer = await session.get(PlatformTimer, world["timer"])
            assert timer is not None and timer.state == "cancelled"
            assert f"merged into {world['target']}" in (timer.outcome or "")
            # The survivor's own work is untouched.
            kept = await session.get(WorkItem, world["kept"])
            assert kept is not None and kept.status == "open"
            kept_timer = await session.get(PlatformTimer, world["kept_timer"])
            assert kept_timer is not None and kept_timer.state == "armed"


async def test_an_agents_merge_leaves_a_held_item_to_its_run() -> None:
    async with _database() as sessions:
        async with sessions() as session:
            world = await _world(session, held=True)
            await _merge(session, world, actor_kind="agent")
        async with sessions() as session:
            held = await session.get(WorkItem, world["loop"])
            assert held is not None and held.status == "in_progress"
            gate = await session.get(WorkItem, world["gate"])
            assert gate is not None and gate.status == "cancelled"


async def test_a_persons_merge_cancels_a_held_item_too() -> None:
    async with _database() as sessions:
        async with sessions() as session:
            world = await _world(session, held=True)
            await _merge(session, world, actor_kind="user")
        async with sessions() as session:
            held = await session.get(WorkItem, world["loop"])
            assert held is not None and held.status == "cancelled"


async def test_the_cleanup_ends_the_work_a_merge_left_before_the_fix_once() -> None:
    async with _database() as sessions:
        async with sessions() as session:
            world = await _world(session)
            # A merge before #4379: the source is gone, its merge event on the survivor, its work open.
            source = await session.get(CtemCase, world["source"])
            session.add(
                CtemCaseEvent(
                    case_id=world["target"], at=NOW, actor="system", kind="merge", from_value=str(world["source"])
                )
            )
            await session.delete(source)
            await session.commit()
        async with sessions() as session:
            out = await store.cancel_merged_away_work(session, now=NOW)
            await session.commit()
            assert out == {"cases": 1, "items": 3, "timers": 1}
        async with sessions() as session:
            for name in ("gate", "loop", "advisory"):
                item = await session.get(WorkItem, world[name])
                assert item is not None and item.status == "cancelled", name
                assert f"merged into {world['target']}" in (item.result or "")
            kept = await session.get(WorkItem, world["kept"])
            assert kept is not None and kept.status == "open"
            assert await store.cancel_merged_away_work(session, now=NOW) == {"cases": 0, "items": 0, "timers": 0}
