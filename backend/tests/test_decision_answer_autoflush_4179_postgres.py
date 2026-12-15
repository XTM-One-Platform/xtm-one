"""A work item answer stays an answer when a query autoflushes between its writes (#4179).

``answer_work_item`` stores ``payload.answer`` while ``needs_human`` is still
true, then runs queries (the demo case lookup of every CTEM gate key, the
recipient audit, the answer consumer read) before it clears ``needs_human``.
Each query autoflushes the payload, so the commit's flush sees no payload
change; the decisions hook used to close the row ``cancelled`` and the case's
gate card read "withdrawn" until the loop wrote its own answered event. The
hook now reads the stored answer's time against the open decision's.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import app.services.work_item as wi_service
import pytest
from app.models import decision_hooks
from app.models.decision import Decision, DecisionEvent
from app.services.company_managed_writes import person_writer
from sqlalchemy import select
from tests.test_work_item_decision_finish_1719_postgres import _asked
from tests.test_work_item_workspace_scope_postgres import (_make_agent,
                                                           _make_user,
                                                           _pointed_at_db,
                                                           _temp_database)

pytestmark = pytest.mark.integration


@pytest.fixture(autouse=True)
def _fresh_table_cache() -> Any:
    decision_hooks._HAS_TABLE.clear()
    yield
    decision_hooks._HAS_TABLE.clear()


async def _decision(sessions: Any, item_id: str) -> tuple[Decision, list[str]]:
    async with sessions() as session:
        [row] = (
            (await session.execute(select(Decision).where(Decision.source_id == uuid.UUID(item_id)))).scalars().all()
        )
        events = (
            (
                await session.execute(
                    select(DecisionEvent.event)
                    .where(DecisionEvent.decision_id == row.id)
                    .order_by(DecisionEvent.created_at)
                )
            )
            .scalars()
            .all()
        )
    return row, list(events)


@pytest.mark.asyncio
async def test_a_ctem_gate_answer_is_recorded_answered_not_cancelled() -> None:
    writer = person_writer(is_admin=False)
    async with _temp_database() as sessions:
        async with sessions() as session:
            person = await _make_user(session, email="gate-answer@example.com")
            agent = await _make_agent(session)
            item = _asked(person, agent, "Remediation decision")
            # A CTEM gate key: the answer path looks its demo case up between the two writes.
            item.correlation_key = f"ctem:case-{uuid.uuid4()}:remediation"
            session.add(item)
            await session.commit()
            item_id = str(item.id)

        async with _pointed_at_db(sessions):
            uid = str(person.id)
            token = decision_hooks.answer_surface.set("web")
            try:
                answered = await wi_service.answer_work_item(
                    item_id, user_id=uid, option="ship", answered_by="Person", writer=writer
                )
            finally:
                decision_hooks.answer_surface.reset(token)

        row, events = await _decision(sessions, item_id)

    assert answered is not None and answered["needs_human"] is False
    assert row.status == "answered", events
    assert row.answer == {"option": "ship", "label": "Ship it"}
    assert row.answered_by == person.id
    assert row.surface == "web"
    assert row.answered_at is not None
    assert events == ["asked", "answered"]


def test_an_answer_stamped_for_the_open_decision_answers_it() -> None:
    opened = datetime(2026, 12, 8, 7, 0, tzinfo=UTC)
    stamped = {"option": "A", "answered_at": (opened + timedelta(seconds=30)).isoformat()}
    assert decision_hooks.answers_open_decision(stamped, opened) is True
    # A naive timestamp is read as UTC.
    assert decision_hooks.answers_open_decision({"answered_at": "2026-12-08T07:00:00"}, opened) is True


@pytest.mark.parametrize(
    ("answer", "ask"),
    [
        pytest.param({"option": "A", "answered_at": "2026-12-08T06:59:59+00:00"}, None, id="older-answer"),
        pytest.param({"option": "A"}, None, id="no-time"),
        pytest.param({"option": "A", "answered_at": "not a time"}, None, id="unreadable-time"),
        pytest.param(
            {"option": "A", "answered_at": "2026-12-08T07:01:00+00:00", "not_applied": "stale_target"},
            None,
            id="not-applied",
        ),
        pytest.param(
            {"option": "wait", "answered_at": "2026-12-08T07:01:00+00:00"},
            {"options": [{"key": "wait", "keeps_waiting": True}]},
            id="keep-waiting",
        ),
        pytest.param(None, None, id="no-answer"),
    ],
)
def test_an_answer_that_did_not_close_the_open_decision_never_answers_it(answer: Any, ask: Any) -> None:
    opened = datetime(2026, 12, 8, 7, 0, tzinfo=UTC)
    assert decision_hooks.answers_open_decision(answer, opened, ask) is False


def test_no_open_decision_means_no_answer() -> None:
    assert decision_hooks.answers_open_decision({"answered_at": "2026-12-08T07:01:00+00:00"}, None) is False
