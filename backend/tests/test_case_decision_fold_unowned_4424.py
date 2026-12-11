"""An unowned dated card folds into its case's open decision, at create and at upgrade (#4424).

The #4388 fold read ``needs_human`` alone; ``_waits_for_person_clause`` also counts an open card
with no owner agent past its ``due_at``. One definition now serves the three.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import select

import app.models  # noqa: F401 - registers every mapper on Base.metadata
from app.models import decision_hooks
from app.models.ctem_case import CtemCase
from app.models.organization import Organization
from app.models.user import User
from app.models.work_item import WORK_ITEM_OPEN_STATUSES, WorkItem
from app.services import work_item as wi
from app.services import work_item_case_decision_fold as fold
from app.services.company_managed_writes import person_writer
from tests.scratch_database import ALL_TABLES, scratch_database
from tests.work_item_owner import add_owner, owner_of

NOW = datetime(2026, 12, 9, 6, 30, tzinfo=UTC)
WRITER = person_writer(is_admin=False)


# -- pure ------------------------------------------------------------------------------------------


def test_waits_for_a_person_has_the_two_branches_of_the_person_queue() -> None:
    owner = uuid.uuid4()
    assert fold.waits_for_a_person(needs_human=True, owner_agent_id=owner, status="blocked", due_at=None)
    assert fold.waits_for_a_person(needs_human=None, owner_agent_id=None, status="open", due_at=NOW)
    # An agent's card, a card with no due date or one a run holds is never the person's.
    assert not fold.waits_for_a_person(needs_human=None, owner_agent_id=owner, status="open", due_at=NOW)
    assert not fold.waits_for_a_person(needs_human=None, owner_agent_id=None, status="open", due_at=None)
    assert not fold.waits_for_a_person(needs_human=False, owner_agent_id=None, status="claimed", due_at=NOW)


# -- PostgreSQL ------------------------------------------------------------------------------------


@asynccontextmanager
async def _database() -> AsyncIterator[Any]:
    decision_hooks._HAS_TABLE.clear()
    async with scratch_database("foldunowned", tables=ALL_TABLES, extensions=("vector",)) as db:
        yield db.sessions


async def _world(sessions: Any, *, with_decision: bool = True) -> dict[str, Any]:
    org = Organization(id=uuid.uuid4(), name="Org", role="primary")
    user = User(id=uuid.uuid4(), email=f"m-{uuid.uuid4().hex[:8]}@test.local", full_name="M", hashed_password="x")
    async with sessions() as session:
        session.add_all([org, user])
        await session.flush()
        case = CtemCase(
            organization_id=org.id,
            vertical="cyber",
            title="Patch Chrome",
            remediation_kind="upgrade",
            keys=["upgrade:google/chrome@1"],
            pinned_issues=[],
            state="waiting_decision",
            state_since=NOW,
        )
        session.add(case)
        await session.flush()
        decision_id = None
        if with_decision:
            decision = WorkItem(
                id=uuid.uuid4(),
                user_id=user.id,
                title=f"Decide the remediation of {case.id}",
                description="brief",
                payload={"ctem_case_id": str(case.id)},
                status="blocked",
                priority="high",
                correlation_key=f"ctem:remediation:{case.id}",
                needs_human=True,
                waits_for_user_id=user.id,
                ask={"question": "Patch?", "options": [{"key": "A", "label": "Yes"}, {"key": "B", "label": "No"}]},
                source="agent",
                last_activity_at=NOW,
            )
            session.add(decision)
            decision_id = decision.id
        await session.commit()
    await add_owner(sessions, user.id)
    return {"user": user, "case": case.id, "decision": decision_id}


async def _sla_brief(user: User, case_id: uuid.UUID, **extra: Any) -> dict:
    return await wi.create_work_item(
        user_id=str(user.id),
        title="SLA briefing",
        description="The case is two days from its SLA.",
        correlation_key=f"sla-brief:{case_id}",
        due_at=NOW + timedelta(days=2),
        writer=WRITER,
        **extra,
    )


@pytest.mark.integration
async def test_an_unowned_dated_card_folds_at_create_once() -> None:
    async with _database() as sessions:
        world = await _world(sessions)
        first = await _sla_brief(world["user"], world["case"])
        second = await _sla_brief(world["user"], world["case"])
        assert first["folded_into"] == second["folded_into"] == str(world["decision"])
        # The answer names the decision from the fold row, whatever the caller reads (#4931).
        for answer in (first, second):
            assert answer["title"] == f"Decide the remediation of {world['case']}"
            assert answer["status"] == "blocked"
        async with sessions() as session:
            briefs = (
                await session.execute(select(WorkItem).where(WorkItem.correlation_key.like("sla-brief:%")))
            ).scalars()
            assert list(briefs) == []
            decision = await session.get(WorkItem, world["decision"])
            assert decision is not None and decision.description.count("Folded into this decision") == 1
            waiting = select(WorkItem.id).where(
                WorkItem.status.in_(WORK_ITEM_OPEN_STATUSES),
                wi._waits_for_person_clause(world["user"].id, NOW + timedelta(days=5)),
            )
            assert set((await session.execute(waiting)).scalars()) == {world["decision"]}


@pytest.mark.integration
async def test_an_unowned_dated_card_on_a_case_with_no_decision_is_created() -> None:
    async with _database() as sessions:
        world = await _world(sessions, with_decision=False)
        created = await _sla_brief(world["user"], world["case"])
        assert "folded_into" not in created and created["correlation_key"] == f"sla-brief:{world['case']}"


@pytest.mark.integration
async def test_an_agent_owned_dated_card_is_created_unchanged() -> None:
    async with _database() as sessions:
        world = await _world(sessions)
        created = await _sla_brief(world["user"], world["case"], owner_agent_id=owner_of(world["user"].id))
        assert "folded_into" not in created and created["correlation_key"] == f"sla-brief:{world['case']}"


@pytest.mark.integration
async def test_the_boot_repair_folds_a_card_filed_before_the_fix() -> None:
    async with _database() as sessions:
        world = await _world(sessions)
        async with sessions() as session:
            card = WorkItem(
                id=uuid.uuid4(),
                user_id=world["user"].id,
                title="SLA briefing",
                description="Filed before the upgrade.",
                payload={},
                status="open",
                priority="medium",
                correlation_key=f"sla-brief:{world['case']}",
                due_at=NOW - timedelta(days=1),
                source="agent",
                last_activity_at=NOW,
            )
            card_id = card.id
            session.add(card)
            await session.commit()
            counts = await fold.repair_case_decisions(session, now=NOW)
            await session.commit()
            assert counts["folded"] == 1
            session.expire_all()
            ended = await session.get(WorkItem, card_id)
            decision = await session.get(WorkItem, world["decision"])
            assert ended is not None and ended.status == "cancelled" and fold.is_platform_cancel(ended.payload)
            assert decision is not None and "Filed before the upgrade." in decision.description
            # Idempotent: a second pass has nothing left.
            assert (await fold.repair_case_decisions(session, now=NOW))["folded"] == 0
