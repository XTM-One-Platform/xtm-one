"""An agent's update never lifts a person's decision without an answer (#2943), against a real PostgreSQL.

An agent run reopening a blocked ``needs_human`` item with ``update_work_item``
is refused and the item keeps its decision and card; the agent cancelling it
and a person's own write go through; the answer path records
``payload.answer`` and reopens it. Marked ``integration``: CI's integration
job runs it.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import app.models  # noqa: F401 - every table, for ALL_TABLES
import pytest
from app.models.agent import Agent
from app.models.user import User
from app.services import work_item as wi_service
from app.services.company_managed_writes import (CompanyManagedWriter,
                                                 agent_writer, person_writer)
from app.services.workspaces import create_workspace
from tests.scratch_database import ALL_TABLES, scratch_database

pytestmark = pytest.mark.integration

PERSON = person_writer(is_admin=False)
ASK = {
    "question": "Remediate the exposed host tonight?",
    "context": "The case found one exposed host.",
    "options": [{"key": "A", "label": "tonight"}, {"key": "B", "label": "Monday"}],
    "recommendation": "A",
}


@asynccontextmanager
async def _database() -> AsyncIterator[Any]:
    async with scratch_database("decisionlift", tables=ALL_TABLES, extensions=("vector",)) as db:
        yield db.sessions


async def _world(sessions: Any) -> tuple[User, Agent]:
    async with sessions() as db:
        user = User(
            id=uuid.uuid4(),
            email=f"member-{uuid.uuid4().hex[:8]}@test.local",
            full_name="Member",
            hashed_password="x",
        )
        db.add(user)
        await db.flush()
        await create_workspace(db, user_id=user.id, name="ops home")
        agent = Agent(id=uuid.uuid4(), name="loop orchestrator", user_id=user.id)
        db.add(agent)
        await db.commit()
        return user, agent


async def _decision(user: User, agent: Agent) -> dict[str, Any]:
    item = await wi_service.create_work_item(
        user_id=str(user.id),
        title="Remediation decision",
        owner_agent_id=str(agent.id),
        needs_human=True,
        ask=ASK,
        writer=PERSON,
    )
    assert item is not None
    return item


def _agent(agent: Agent) -> CompanyManagedWriter:
    return agent_writer(is_company_managed=False, agent_id=agent.id)


async def test_an_agent_reopening_a_decision_is_refused_and_the_item_is_unchanged() -> None:
    async with _database() as sessions:
        user, agent = await _world(sessions)
        item = await _decision(user, agent)
        assert item["status"] == "blocked"
        with pytest.raises(ValueError, match="answer_decision_as_delegate"):
            await wi_service.update_work_item(
                item["id"],
                user_id=str(user.id),
                status="open",
                note="option A chosen",
                writer=_agent(agent),
                writer_run_ids=(uuid.uuid4(),),
            )
        after = await wi_service.get_work_item(item["id"], user_id=str(user.id))
        assert after is not None
        assert after["status"] == "blocked"
        assert after["needs_human"] is True
        assert after["ask"]["question"] == ASK["question"]
        assert "option A chosen" not in (after.get("description") or "")


async def test_the_agent_may_cancel_its_decision_and_a_person_may_reopen_it() -> None:
    async with _database() as sessions:
        user, agent = await _world(sessions)
        withdrawn = await _decision(user, agent)
        cancelled = await wi_service.update_work_item(
            withdrawn["id"],
            user_id=str(user.id),
            status="cancelled",
            note="question withdrawn",
            writer=_agent(agent),
            writer_run_ids=(uuid.uuid4(),),
        )
        assert cancelled is not None
        assert cancelled["status"] == "cancelled"
        reopened = await _decision(user, agent)
        by_person = await wi_service.update_work_item(
            reopened["id"], user_id=str(user.id), status="open", writer=PERSON
        )
        assert by_person is not None
        assert by_person["status"] == "open"


async def test_the_answer_path_records_the_answer_and_reopens_it() -> None:
    async with _database() as sessions:
        user, agent = await _world(sessions)
        item = await _decision(user, agent)
        answered = await wi_service.answer_work_item(
            item["id"], user_id=str(user.id), option="A", answered_by="Member", writer=PERSON
        )
        assert answered is not None
        assert answered["status"] == "open"
        assert answered["payload"]["answer"]["option"] == "A"
