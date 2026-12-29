"""A case its own loop reminder run works is never raised as stalled (#6505).

The "Loop reminder due" listener orders its runs by the timer's key, ``ctem-loop-reminder:<case id>``.
The stall check did not recognise that key: once the timer fired (no longer armed), the case was raised
while its reminder run was queued or running, and a second loop run started on it. Run on PostgreSQL
with the real sweep and the real start check (``stale_stall``).
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

import app.models  # noqa: F401 - registers every mapper on Base.metadata
from app.agents.builtin_agents import CTEM_LOOP_REMINDER_PREFIX
from app.models.agent import Agent
from app.models.assignment import AssignmentRun
from app.models.ctem_case import CtemCase
from app.models.orchestration import OrchestrationExecution
from app.models.organization import Organization
from app.models.user import User
from app.services.assignment_dispatch import ORDERING_KEY_CONTEXT
from app.services.ctem.cases import case_stall as stall
from app.services.ctem.scoping import pending_events
from tests.scratch_database import ALL_TABLES, scratch_database

pytestmark = pytest.mark.integration

NOW = datetime(2026, 12, 22, 9, 1, 41, tzinfo=UTC)
IDLE = NOW - timedelta(days=1)
BUSY = "another loop run is already working on it"


@asynccontextmanager
async def _database() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    async with scratch_database("ctemstallreminder", tables=ALL_TABLES, extensions=("vector",)) as db:
        yield db.sessions


async def _world(session: AsyncSession, *, updated_at: datetime = IDLE) -> tuple[uuid.UUID, uuid.UUID]:
    """An open case with no gate and no armed reminder, in its state for a day; its id and the loop agent's."""
    org = Organization(id=uuid.uuid4(), name="Org", role="primary")
    admin = User(id=uuid.uuid4(), email="admin@test.local", full_name="Admin", hashed_password="x", role="admin")
    session.add_all([org, admin])
    await session.flush()
    agent = Agent(id=uuid.uuid4(), name="Loop", user_id=admin.id)
    case = CtemCase(
        id=uuid.uuid4(),
        organization_id=org.id,
        vertical="cyber",
        title="Upgrade Tomcat",
        remediation_kind="upgrade",
        keys=["upgrade:apache/tomcat@9"],
        pinned_issues=[],
        state="analyzing",
        state_since=IDLE,
        updated_at=updated_at,
    )
    session.add_all([agent, case])
    await session.commit()
    return case.id, agent.id


async def _reminder_run(session: AsyncSession, agent_id: uuid.UUID, case_id: uuid.UUID, status: str) -> AssignmentRun:
    """A run of the reminder listener for *case_id*, created 90 seconds before the sweep."""
    run = AssignmentRun(
        id=uuid.uuid4(),
        agent_id=agent_id,
        status=status,
        created_at=NOW - timedelta(seconds=90),
        trigger_context={
            "type": "platform_event",
            "event": "timer.due",
            ORDERING_KEY_CONTEXT: f"{CTEM_LOOP_REMINDER_PREFIX}{case_id}",
        },
    )
    session.add(run)
    await session.commit()
    return run


async def _raised(session: AsyncSession) -> int:
    """How many cases the sweep raises now; its writes are rolled back so the next read starts clean."""
    count = await stall.sweep_stalled(session, events=pending_events.PendingEvents(), now=NOW)
    await session.rollback()
    return count


@pytest.mark.parametrize("status", ["queued", "running"])
async def test_a_queued_or_running_reminder_run_holds_its_case(status: str) -> None:
    async with _database() as sessions, sessions() as session:
        case_id, agent_id = await _world(session)
        assert await _raised(session) == 1
        assert await stall.stale_stall(session, case_id, now=NOW) is None
        await _reminder_run(session, agent_id, case_id, status)
        assert await _raised(session) == 0
        assert await stall.stale_stall(session, case_id, now=NOW) == BUSY


async def test_a_task_the_reminder_run_spawned_holds_the_case_until_it_ends() -> None:
    async with _database() as sessions, sessions() as session:
        case_id, agent_id = await _world(session)
        run = await _reminder_run(session, agent_id, case_id, "completed")
        task: Any = OrchestrationExecution(
            adapter=stall.BACKGROUND_TASK_ADAPTER, state="pending", payload={"parent_run_id": str(run.id)}
        )
        session.add(task)
        await session.commit()
        assert await _raised(session) == 0
        assert await stall.stale_stall(session, case_id, now=NOW) == BUSY

        # Run and task finished, nothing filed or armed: the case waits on nobody again.
        await session.refresh(task)
        task.state = "completed"
        await session.commit()
        assert await _raised(session) == 1
        assert await stall.stale_stall(session, case_id, now=NOW) is None


async def test_a_reminder_run_of_another_case_does_not_hold_this_one() -> None:
    async with _database() as sessions, sessions() as session:
        case_id, agent_id = await _world(session)
        await _reminder_run(session, agent_id, uuid.uuid4(), "running")
        assert await _raised(session) == 1
        assert await stall.stale_stall(session, case_id, now=NOW) is None


async def test_an_active_case_its_reminder_run_worked_in_the_window_is_not_unworked() -> None:
    """The #5306 branch: a case that keeps receiving signals counts a finished reminder run as work."""
    async with _database() as sessions, sessions() as session:
        case_id, agent_id = await _world(session, updated_at=NOW - timedelta(minutes=1))
        assert await _raised(session) == 1
        await _reminder_run(session, agent_id, case_id, "completed")
        assert await _raised(session) == 0
