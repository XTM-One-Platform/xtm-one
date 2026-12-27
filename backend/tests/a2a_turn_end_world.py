"""One agent, one partner and a database, for the tests of a turn that has no conversation (#6786).

A test module wraps :func:`partner_world` in its own ``world`` fixture. The delegation rows, the
callback and the collect are the real ones; the partner answers when the test says so.
"""

from __future__ import annotations

import contextlib
import uuid
from collections.abc import AsyncIterator
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
from sqlalchemy import select, update

import app.models  # noqa: F401 - registers every mapper on Base.metadata
from app.a2a import providers
from app.a2a.client import callbacks, delegation
from app.a2a.client.delegation import CallingRun
from app.models.a2a import MECHANISM_CALLED_BACK, A2ADelegation
from app.models.agent import Agent
from app.models.assignment import AssignmentRun
from app.models.integration import Integration
from app.models.user import User
from app.services import platform_events
from tests.a2a_chat_gate import stub_chat_gate
from tests.a2a_client_stubs import PollClock, SlowPartnerTask, client_for, settings_row
from tests.scratch_database import ALL_TABLES, scratch_database

TASK = "partner-task-1"
#: The turns that carry a run of their own, as their triggers name it.
OWN_RUNS = ["a2a_external", "sub_agent", "scheduled_work_item"]


@contextlib.asynccontextmanager
async def partner_world(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[SimpleNamespace]:
    """A person, an agent and another, and one partner that answers when the test says so."""
    stub_chat_gate(monkeypatch)
    monkeypatch.setattr(delegation, "verdict_is_stale", lambda _s: False)
    monkeypatch.setattr(delegation, "outbound_headers", AsyncMock(return_value={"Authorization": "Bearer minted"}))
    monkeypatch.setattr(delegation, "asyncio", PollClock())
    monkeypatch.setattr(delegation.app_settings, "a2a_client_delegation_ceiling_seconds", 0.05)
    partner = SlowPartnerTask(task_id=TASK)
    monkeypatch.setattr(httpx, "AsyncClient", client_for(partner.handler))
    target = settings_row(
        id=None, declared_name="Partner Agent", declared_skills=[], declared_description=None, target_id=None
    )
    monkeypatch.setattr(providers, "get_settings", AsyncMock(return_value=target))
    monkeypatch.setattr(providers, "outbound_targets", AsyncMock(return_value=[target]))
    monkeypatch.setattr(callbacks, "_target_of", AsyncMock(return_value=target))
    monkeypatch.setattr(delegation, "_target_for", AsyncMock(return_value=target))
    published: list[dict[str, Any]] = []
    seen: set[str | None] = set()

    async def _publish(name: str, data: dict[str, Any], *, event_id: str | None = None) -> str | None:
        assert name == platform_events.A2A_DELEGATION_COMPLETED
        if event_id not in seen:
            seen.add(event_id)
            published.append(data)
        return event_id

    monkeypatch.setattr(platform_events, "publish", _publish)
    async with (
        scratch_database("a2aturnend", tables=ALL_TABLES, extensions=("vector",)) as db,
        db.sessions() as session,
    ):
        users = [User(email=f"{uuid.uuid4().hex[:8]}@test.local", full_name="T", hashed_password="x") for _ in "ab"]
        session.add_all(users)
        await session.flush()
        agents = [Agent(id=uuid.uuid4(), name=name, user_id=users[0].id) for name in ("Agent", "Other")]
        integration = Integration(
            id=uuid.uuid4(), provider="oauth_a2a", name="partner", user_id=users[0].id, status="connected"
        )
        session.add_all([*agents, integration])
        await session.commit()
        session.expunge(integration)
        yield SimpleNamespace(
            sessions=db.sessions,
            user=users[0].id,
            stranger=users[1].id,
            agent=agents[0].id,
            other=agents[1].id,
            integration=integration,
            partner=partner,
            published=published,
        )
        await delegation.drain_background_a2a()


async def run(world: SimpleNamespace, trigger: str = "sub_agent", *, agent: uuid.UUID | None = None) -> uuid.UUID:
    async with world.sessions() as db:
        run = AssignmentRun(
            agent_id=agent or world.agent, user_id=world.user, status="running", trigger_context={"type": trigger}
        )
        db.add(run)
        await db.commit()
        return run.id


async def status(world: SimpleNamespace, run_id: uuid.UUID, status: str | None = None) -> str:
    async with world.sessions() as db:
        if status:
            await db.execute(update(AssignmentRun).where(AssignmentRun.id == run_id).values(status=status))
            await db.commit()
        return (await db.execute(select(AssignmentRun.status).where(AssignmentRun.id == run_id))).scalar_one()


async def rows(world: SimpleNamespace) -> list[A2ADelegation]:
    async with world.sessions() as db:
        rows = await db.execute(select(A2ADelegation).order_by(A2ADelegation.submitted_at))
        return list(rows.scalars().all())


async def partner_answers(world: SimpleNamespace) -> None:
    """The partner finishes and calls back; the answer is read on the ordinary path."""
    world.partner.finish("the partner's answer")
    [row] = await rows(world)
    async with world.sessions() as db:
        await callbacks.on_partner_finished(db, await db.get(A2ADelegation, row.id), mechanism=MECHANISM_CALLED_BACK)
        await db.commit()


async def collect(world: SimpleNamespace, **calling: Any) -> Any:
    fields: dict[str, Any] = {"agent_id": world.agent, "user_id": world.user, "run_ref": uuid.uuid4(), **calling}
    async with world.sessions() as db:
        result = await delegation.delegate(
            db, world.integration, settings_row(), continue_task_id=TASK, calling=CallingRun(**fields)
        )
        await db.commit()
        return result
