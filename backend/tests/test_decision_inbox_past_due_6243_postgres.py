# SPDX-License-Identifier: Apache-2.0

"""Review lists every item the home notice counts (#6243), against PostgreSQL.

The home notice "N work items are waiting for you" counts the person's decisions
(``needs_human``) and their ownerless items left open past their due date
(``work_item._waits_for_person_clause``). Review opens the "Waiting for me" view,
fed by ``GET /decisions/waiting``, which listed decisions only: the past-due item
was counted and never listed. The inbox now lists it too, as a ``past_due`` row
that opens the item.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

import app.services.work_item as wi_service
from app.core.config import settings
from app.models import decision_hooks
from app.models.work_item import WorkItem
from app.services import decision_inbox
from tests.test_work_item_workspace_scope_postgres import (
    _make_agent,
    _make_user,
    _pointed_at_db,
    _temp_database,
)

pytestmark = pytest.mark.integration


@pytest.fixture(autouse=True)
def _switch_on(monkeypatch: pytest.MonkeyPatch):
    decision_hooks._HAS_TABLE.clear()
    decision_inbox._switch_cache.clear()
    monkeypatch.setattr(settings, "decisions_read_enabled", True)
    yield
    decision_hooks._HAS_TABLE.clear()
    decision_inbox._switch_cache.clear()


@pytest.mark.asyncio
async def test_review_lists_every_work_item_the_home_notice_counts() -> None:
    now = datetime.now(UTC)
    async with _temp_database() as sessions:
        async with sessions() as session:
            person = await _make_user(session, email="reader@example.com")
            other = await _make_user(session, email="other@example.com")
            agent = await _make_agent(session, name="Gatekeeper")
            decision = WorkItem(
                id=uuid.uuid4(), user_id=person.id, owner_agent_id=agent.id, title="Renew the licence", status="open"
            )
            past_due = WorkItem(
                id=uuid.uuid4(),
                user_id=person.id,
                title="Seeded by the lab: past due",
                status="open",
                due_at=now - timedelta(days=1),
            )
            not_due = WorkItem(
                id=uuid.uuid4(), user_id=person.id, title="Due tomorrow", status="open", due_at=now + timedelta(days=1)
            )
            theirs = WorkItem(
                id=uuid.uuid4(), user_id=other.id, title="Not yours", status="open", due_at=now - timedelta(days=1)
            )
            session.add_all([decision, past_due, not_due, theirs])
            await session.commit()
            decision.needs_human = True
            decision.status = "blocked"
            decision.ask = {"question": "Renew for a year?"}
            await session.commit()

        async with _pointed_at_db(sessions):
            counted = await wi_service.work_items_waiting_for_person(user_id=str(person.id))
        async with sessions() as session:
            inbox = await decision_inbox.waiting_for(session, SimpleNamespace(id=person.id, is_admin=False))

    assert inbox["enabled"] is True
    listed = [row for row in inbox["items"] if row["source_type"] == "work_item"]
    # The invariant of the notice: every counted item is listed by the destination Review opens.
    assert counted["count"] == len(listed) == 2
    assert {row["source_id"] for row in listed} == {str(decision.id), str(past_due.id)}
    row = next(r for r in listed if r["kind"] == "past_due")
    assert row["id"] == f"past_due:{past_due.id}"
    assert row["question"] == "Seeded by the lab: past due"
    # The title is said once: From reads "Past due" alone.
    assert row["origin"] is None
    assert row["link"] == f"/tasks/work-items/{past_due.id}"
    assert row["can_answer"] is False
    assert row["deadline"]
    # Soonest deadline first: the past-due row leads, the undated decision follows.
    assert [r["kind"] for r in listed] == ["past_due", "work_item"]


@pytest.mark.asyncio
async def test_a_past_due_item_with_a_decision_is_listed_once() -> None:
    now = datetime.now(UTC)
    async with _temp_database() as sessions:
        async with sessions() as session:
            person = await _make_user(session, email="reader@example.com")
            item = WorkItem(
                id=uuid.uuid4(), user_id=person.id, title="Pick a plan", status="open", due_at=now - timedelta(hours=2)
            )
            session.add(item)
            await session.commit()
            item.needs_human = True
            item.ask = {"question": "Which plan?"}
            await session.commit()

        async with _pointed_at_db(sessions):
            counted = await wi_service.work_items_waiting_for_person(user_id=str(person.id))
        async with sessions() as session:
            inbox = await decision_inbox.waiting_for(session, SimpleNamespace(id=person.id, is_admin=False))

    listed = [row for row in inbox["items"] if row["source_id"] == str(item.id)]
    assert counted["count"] == 1
    assert [row["kind"] for row in listed] == ["work_item"]
