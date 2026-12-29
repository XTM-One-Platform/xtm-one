# SPDX-License-Identifier: Apache-2.0

"""A decision answered with a ``keeps_waiting`` option is no wait on a person (#7227).

The answer is recorded and starts no run, so a case whose only decision was answered this way had
nobody and nothing following it, and the stall sweep read it as waiting on a person. Run on
PostgreSQL with the real sweep, the real start check and the real answer path.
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
import app.services.work_item as wi_service
from app.agents.builtin_agents import CTEM_LOOP_REMINDER_PREFIX
from app.models.agent import Agent
from app.models.ctem_case import CtemCase
from app.models.organization import Organization
from app.models.platform_timer import TIMER_ARMED, PlatformTimer
from app.models.user import User
from app.models.work_item import WorkItem
from app.services.company_managed_writes import person_writer
from app.services.ctem.cases import case_stall as stall
from app.services.ctem.cases import decision_group_cards
from app.services.ctem.decisions import decision_groups as groups
from app.services.ctem.scoping import pending_events, stale_decisions
from tests.scratch_database import ALL_TABLES, scratch_database
from tests.test_work_item_workspace_scope_postgres import _pointed_at_db

pytestmark = pytest.mark.integration

GATED = "it already waits on a gate or a reminder"


def _ask(*, flagged: bool) -> dict[str, Any]:
    wait: dict[str, Any] = {"key": "wait", "label": "Wait another week", "effect": "The ticket is read again."}
    if flagged:
        wait["keeps_waiting"] = True
    return {
        "question": "The ticket has not moved for a week. Send a message?",
        "context": "Open since last week.",
        "options": [{"key": "send", "label": "Send a message", "effect": "A message is sent."}, wait],
        "recommendation": "send",
    }


@asynccontextmanager
async def _database() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    async with scratch_database("ctemkeptanswer", tables=ALL_TABLES, extensions=("vector",)) as db:
        yield db.sessions


async def _world(
    sessions: async_sessionmaker[AsyncSession], *, flagged: bool = True, **item_fields: Any
) -> tuple[uuid.UUID, str, str]:
    """An idle open case and its one decision, asked and unanswered; the case, person and item ids."""
    idle = datetime.now(UTC) - timedelta(days=1)
    async with sessions() as session:
        org = Organization(id=uuid.uuid4(), name="Org", role="primary")
        person = User(id=uuid.uuid4(), email="p@test.local", full_name="P", hashed_password="x", role="admin")
        session.add_all([org, person])
        await session.flush()
        agent = Agent(id=uuid.uuid4(), name="Loop", user_id=person.id)
        case = CtemCase(
            id=uuid.uuid4(),
            organization_id=org.id,
            vertical="cyber",
            title="Upgrade Tomcat",
            remediation_kind="upgrade",
            keys=["upgrade:apache/tomcat@9"],
            pinned_issues=[],
            state="remediating",
            state_since=idle,
            updated_at=idle,
        )
        session.add_all([agent, case])
        await session.flush()
        fields: dict[str, Any] = {
            "status": "blocked",
            "needs_human": True,
            "ask": _ask(flagged=flagged),
            "payload": {},
            "correlation_key": f"ctem:f1:ticket-status:{case.id}",
            **item_fields,
        }
        item = WorkItem(
            id=uuid.uuid4(),
            user_id=person.id,
            owner_agent_id=agent.id,
            is_company_managed=False,
            title="Ticket unchanged",
            priority="medium",
            source="agent",
            last_activity_at=idle,
            **fields,
        )
        session.add(item)
        await session.commit()
        return case.id, str(person.id), str(item.id)


async def _answer(sessions: async_sessionmaker[AsyncSession], person: str, item: str, option: str) -> dict[str, Any]:
    async with _pointed_at_db(sessions):
        answered = await wi_service.answer_work_item(
            item, user_id=person, option=option, answered_by="P", writer=person_writer(is_admin=True)
        )
    assert answered is not None
    return answered


async def _stall(sessions: async_sessionmaker[AsyncSession], case_id: uuid.UUID) -> tuple[int, str | None]:
    """How many cases the sweep raises now, and why a stalled run on the case would be skipped."""
    async with sessions() as session:
        raised = await stall.sweep_stalled(session, events=pending_events.PendingEvents())
        await session.rollback()
        return raised, await stall.stale_stall(session, case_id)


async def test_a_kept_answer_stops_holding_its_case() -> None:
    async with _database() as sessions:
        case_id, person, item = await _world(sessions)
        # Unanswered: the case waits on its person.
        assert await _stall(sessions, case_id) == (0, GATED)
        kept = await _answer(sessions, person, item, "wait")
        assert (kept["status"], kept["needs_human"]) == ("blocked", True)
        assert await _stall(sessions, case_id) == (1, None)


async def test_an_armed_reminder_still_holds_the_case() -> None:
    async with _database() as sessions:
        case_id, person, item = await _world(sessions)
        await _answer(sessions, person, item, "wait")
        async with sessions() as session:
            row = await session.get(WorkItem, uuid.UUID(item))
            assert row is not None
            session.add(
                PlatformTimer(
                    user_id=row.user_id,
                    agent_id=row.owner_agent_id,
                    correlation_key=f"{CTEM_LOOP_REMINDER_PREFIX}{case_id}",
                    due_at=datetime.now(UTC) + timedelta(days=7),
                    state=TIMER_ARMED,
                    payload={},
                )
            )
            await session.commit()
        assert await _stall(sessions, case_id) == (0, GATED)


async def test_the_same_option_without_the_flag_reopens_the_item_to_its_owner() -> None:
    """The transition the "Gate answered" listener hears: blocked to open, answered."""
    async with _database() as sessions:
        _case_id, person, item = await _world(sessions, flagged=False)
        answered = await _answer(sessions, person, item, "wait")
        assert (answered["status"], answered["needs_human"]) == ("open", False)
        assert answered["payload"]["answer"]["option"] == "wait"


async def test_a_kept_answer_blocked_on_another_item_still_holds_the_case() -> None:
    """The end of the item it waits on gives the card back (``release_satisfied_dependencies``)."""
    async with _database() as sessions:
        case_id, person, item = await _world(sessions, blocked_on=[str(uuid.uuid4())])
        await _answer(sessions, person, item, "wait")
        assert await _stall(sessions, case_id) == (0, GATED)


async def test_later_on_a_grouped_decision_still_holds_its_member_case() -> None:
    async with _database() as sessions:
        group_id = uuid.uuid4()
        case_id, person, member_id = await _world(
            sessions,
            needs_human=None,
            blocked_on=[str(group_id)],
            blocked_reason=f"{stale_decisions.GROUPED_REASON_LEAD}{group_id}",
            correlation_key="ctem:validation:placeholder",
        )
        async with sessions() as session:
            member = await session.get(WorkItem, uuid.UUID(member_id))
            assert member is not None
            member.correlation_key = f"ctem:validation:{case_id}"
            ask = _ask(flagged=False)
            ask["options"].append({"key": decision_group_cards.LATER, "label": "Later", "keeps_waiting": True})
            session.add(
                WorkItem(
                    id=group_id,
                    user_id=member.user_id,
                    owner_agent_id=member.owner_agent_id,
                    is_company_managed=False,
                    title="Validate 1 case",
                    status="blocked",
                    needs_human=True,
                    priority="medium",
                    source="agent",
                    payload={},
                    ask=ask,
                    correlation_key=groups.group_key("validation", person),
                    last_activity_at=datetime.now(UTC),
                )
            )
            await session.commit()
        kept = await _answer(sessions, person, str(group_id), decision_group_cards.LATER)
        assert (kept["status"], kept["payload"]["answer"]["option"]) == ("blocked", decision_group_cards.LATER)
        assert await _stall(sessions, case_id) == (0, GATED)
