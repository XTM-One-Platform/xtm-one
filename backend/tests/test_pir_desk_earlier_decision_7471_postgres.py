"""#7471: the search the PIR desk is told to run, against real PostgreSQL.

A campaign scored below the minimum in an earlier run, with no row left in the
desk's shared state, comes back in a new report: the search finds that run and the
excerpt carries the decision. It lists the desk's own runs only, never another
agent's nor one that belongs to another person.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
import pytest_asyncio

import app.core.database as database
import app.models  # noqa: F401 - registers every table on Base.metadata
from app.models.agent import Agent
from app.models.assignment import AssignmentRun
from app.models.user import User
from app.services.builtin_tools import build_agent_builder_tool
from app.tools.base import ToolCall
from tests.scratch_database import ALL_TABLES, scratch_database

pytestmark = pytest.mark.integration

CAMPAIGN = "campaign--5f0c8e52-6a1d-5b1e-9a53-0a3f6f1f7471"
UNKNOWN = "campaign--00000000-0000-5000-8000-000000007471"


@dataclass
class World:
    caller: uuid.UUID
    desk: uuid.UUID
    rejected: uuid.UUID
    current: uuid.UUID
    other_agent: uuid.UUID
    other_person: uuid.UUID


def _run(
    agent: Agent, user: User, result: str | None, *, days: int, company: bool = True, **over: Any
) -> AssignmentRun:
    at = datetime.now(UTC) - timedelta(days=days)
    fields: dict[str, Any] = {
        "id": uuid.uuid4(),
        "agent_id": agent.id,
        "user_id": user.id,
        "is_company_managed": company,
        "status": "completed",
        "created_at": at,
        "started_at": at,
        "completed_at": at + timedelta(seconds=60),
        "result_summary": result,
        "trigger_payload": {"entity_id": CAMPAIGN},
        "trigger_context": {"type": "integration_event"},
    }
    return AssignmentRun(**{**fields, **over})


@pytest_asyncio.fixture
async def world() -> AsyncIterator[World]:
    async with (
        scratch_database("pir7471", tables=ALL_TABLES, extensions=("vector",), skip_without_extensions=True) as scratch,
        scratch.sessions() as db,
    ):
        admin, person = (
            User(email=f"{role}-{uuid.uuid4().hex[:8]}@example.com", hashed_password="x", full_name=role, role=role)
            for role in ("admin", "user")
        )
        db.add_all([admin, person])
        await db.flush()
        desk, other = (
            Agent(id=uuid.uuid4(), name=name, user_id=admin.id, slug=f"{name}-{uuid.uuid4().hex[:8]}")
            for name in ("desk", "other")
        )
        db.add_all([desk, other])
        await db.flush()
        answer = json.dumps(
            {
                "summary": "One campaign triaged, nothing filed. " + "Context. " * 60,
                "triaged": [f"{CAMPAIGN}: PIR Energy 48, minimum 60, not filed: two sector links, no new activity"],
                "missing_context": [],
            }
        )
        rejected = _run(desk, admin, answer, days=12)
        current = _run(desk, admin, None, days=0, status="running", completed_at=None)
        elsewhere = _run(other, admin, answer, days=3)
        private = _run(desk, person, answer, days=2, company=False)
        db.add_all([rejected, current, elsewhere, private])
        await db.commit()
        yield World(admin.id, desk.id, rejected.id, current.id, elsewhere.id, private.id)


async def _call(world: World, name: str, **arguments: Any) -> str:
    async with database.async_session() as db:
        _defs, executor = build_agent_builder_tool(db, str(world.caller), agent_id=str(world.desk))
        return str((await executor.execute_tool(ToolCall(id="c", name=name, arguments=arguments))).content)


async def _search(world: World, entity: str) -> str:
    return await _call(world, "list_runs", agent_id=str(world.desk), search=entity, status="completed", limit=10)


@pytest.mark.asyncio
async def test_a_rejected_entity_that_comes_back_leads_to_its_earlier_decision(world: World) -> None:
    listed = await _search(world, CAMPAIGN)
    assert str(world.rejected) in listed
    # The run doing the search carries the entity in its own trigger: never its own precedent.
    assert str(world.current) not in listed
    excerpt = await _call(world, "get_run", run_id=str(world.rejected), search=CAMPAIGN)
    assert "PIR Energy 48, minimum 60, not filed: two sector links" in excerpt
    # The excerpts, not the whole answer.
    assert "Context. " * 60 not in excerpt


@pytest.mark.asyncio
async def test_the_search_lists_the_desks_own_runs_only(world: World) -> None:
    listed = await _search(world, CAMPAIGN)
    assert str(world.other_agent) not in listed
    # Even for an administrator, whose agent could open any run by its id.
    assert str(world.other_person) not in listed


@pytest.mark.asyncio
async def test_an_entity_with_no_earlier_run_is_answered_as_not_matched(world: World) -> None:
    assert "No runs matched" in await _search(world, UNKNOWN)
