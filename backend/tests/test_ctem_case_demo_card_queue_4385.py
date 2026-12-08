"""A demo copy's gate card stays out of the person queues and stale totals, and expires (#4385)."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

import app.models  # noqa: F401 - registers every mapper on Base.metadata
from app.models import decision_hooks
from app.models.ctem_case import CtemCase, CtemCaseEvent
from app.models.organization import Organization
from app.models.user import User
from app.models.work_item import WORK_ITEM_OPEN_STATUSES, WorkItem
from app.services import ctem_case_demo as demo
from app.services import work_item as wi
from tests.scratch_database import ALL_TABLES, scratch_database

NOW = datetime(2026, 12, 8, 9, 0, tzinfo=UTC)


# -- pure ------------------------------------------------------------------------------------------


def test_a_demo_card_is_never_stale_and_a_production_card_still_is() -> None:
    old = NOW - timedelta(days=30)
    base = {"status": "blocked", "due_at": old, "last_activity_at": old, "created_at": old, "blocked_on": None}
    production = SimpleNamespace(**base, payload={"ctem_case_id": "x"}, action_mode=None, blocked_on_refs=None)
    flagged = SimpleNamespace(**base, payload={demo.DEMO_CARD_KEY: True}, action_mode=None, blocked_on_refs=None)
    # A card filed before #4385 carries the reset replay alone: it reads as a demo card too.
    legacy = SimpleNamespace(**base, payload={demo.RESET_PAYLOAD_KEY: {}}, action_mode=None, blocked_on_refs=None)
    assert wi.work_item_stale_reason(production, NOW) is not None  # type: ignore[arg-type]
    assert wi.work_item_stale_reason(flagged, NOW) is None  # type: ignore[arg-type]
    assert wi.work_item_stale_reason(legacy, NOW) is None  # type: ignore[arg-type]


def test_the_demo_flag_lives_on_the_card_payload_never_its_title() -> None:
    assert demo.DEMO_CARD_KEY == "ctem_demo"
    assert demo.DEMO_CARD_LIFETIME == timedelta(days=7)


# -- PostgreSQL ------------------------------------------------------------------------------------


@asynccontextmanager
async def _database() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    decision_hooks._HAS_TABLE.clear()
    async with scratch_database("ctemdemoqueue", tables=ALL_TABLES, extensions=("vector",)) as db:
        yield db.sessions


async def _world(session: AsyncSession) -> dict[str, Any]:
    org = Organization(id=uuid.uuid4(), name="Org", role="primary")
    admin = User(
        id=uuid.uuid4(), email=f"a-{uuid.uuid4().hex[:8]}@test.local", full_name="A", hashed_password="x", role="admin"
    )
    session.add_all([org, admin])
    await session.flush()
    copy = CtemCase(
        organization_id=org.id,
        vertical="cyber",
        title="Patch Edge",
        remediation_kind="upgrade",
        keys=["upgrade:microsoft/edge@1"],
        pinned_issues=[],
        state="waiting_decision",
        state_since=NOW,
        demo=True,
    )
    live = CtemCase(
        organization_id=org.id,
        vertical="cyber",
        title="Patch Chrome",
        remediation_kind="upgrade",
        keys=["upgrade:google/chrome@1"],
        pinned_issues=[],
        state="waiting_decision",
        state_since=NOW,
    )
    session.add_all([copy, live])
    await session.flush()
    old = NOW - timedelta(days=10)

    def card(case: CtemCase, payload: dict[str, Any]) -> WorkItem:
        return WorkItem(
            id=uuid.uuid4(),
            user_id=admin.id,
            title=f"Mobilize case {case.id}",
            payload={"ctem_case_id": str(case.id), **payload},
            status="blocked",
            priority="high",
            correlation_key=f"ctem:f1:case-mobilize:{case.id}",
            needs_human=True,
            waits_for_user_id=admin.id,
            ask={"question": "Mobilize?", "options": [{"key": "A", "label": "Yes"}, {"key": "B", "label": "No"}]},
            source="agent",
            created_at=old,
            last_activity_at=old,
        )

    demo_card = card(copy, {demo.RESET_PAYLOAD_KEY: {"state": "remediating"}, demo.DEMO_CARD_KEY: True})
    prod_card = card(live, {})
    session.add_all([demo_card, prod_card])
    await session.commit()
    return {"admin": admin.id, "copy": copy.id, "demo_card": demo_card.id, "prod_card": prod_card.id}


@pytest.mark.integration
async def test_a_demo_card_is_out_of_waiting_for_me_and_the_stale_count() -> None:
    async with _database() as sessions, sessions() as session:
        world = await _world(session)
        waiting = select(WorkItem.id).where(
            WorkItem.status.in_(WORK_ITEM_OPEN_STATUSES), wi._waits_for_person_clause(world["admin"], NOW)
        )
        assert set((await session.execute(waiting)).scalars()) == {world["prod_card"]}
        stale = select(WorkItem.id).where(WorkItem.status.in_(WORK_ITEM_OPEN_STATUSES), wi._stale_sql_clause(NOW))
        assert world["demo_card"] not in set((await session.execute(stale)).scalars())
        # The copy's page still reads its card by its key.
        found = await session.execute(
            select(func.count()).select_from(WorkItem).where(WorkItem.correlation_key.like(f"%{world['copy']}"))
        )
        assert found.scalar_one() == 1


@pytest.mark.integration
async def test_an_unanswered_demo_card_expires_with_a_note_on_the_copy() -> None:
    async with _database() as sessions, sessions() as session:
        world = await _world(session)
        assert await demo.expire_demo_cards(session, now=NOW) == 1
        await session.commit()
        session.expire_all()
        expired = await session.get(WorkItem, world["demo_card"])
        kept = await session.get(WorkItem, world["prod_card"])
        assert expired is not None and expired.status == "cancelled" and not expired.needs_human
        assert kept is not None and kept.status == "blocked" and kept.needs_human is True
        notes = (
            await session.execute(
                select(CtemCaseEvent).where(CtemCaseEvent.case_id == world["copy"], CtemCaseEvent.kind == "note")
            )
        ).scalars()
        assert [n.reason for n in notes] == [demo.DEMO_CARD_EXPIRED_NOTE.format(days=7)]
        # A second sweep has nothing left to cancel.
        assert await demo.expire_demo_cards(session, now=NOW) == 0


@pytest.mark.integration
async def test_a_young_demo_card_is_kept() -> None:
    async with _database() as sessions, sessions() as session:
        await _world(session)
        assert await demo.expire_demo_cards(session, now=NOW - timedelta(days=5)) == 0
