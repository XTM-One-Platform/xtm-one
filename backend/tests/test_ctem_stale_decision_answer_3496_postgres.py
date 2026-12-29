"""An answer to an ungrouped decision flagged stale on retarget is recorded, never applied (#3496).

The decision keeps waiting on its own card with its ask; the answer is stored on
``payload.answer`` with ``not_applied`` and a stamped note naming the retarget, and
no blocked-to-open transition is published, so the "Gate answered" listener never
reopens the case's blocked step. A decision with no flag is answered as before.
"""

from __future__ import annotations

import uuid

import pytest

import app.services.work_item as wi_service
from app.services.company_managed_writes import person_writer
from app.services.ctem.cases import decision_notes, decision_recheck
from app.services.ctem.decisions import decision_retarget as retarget
from tests.test_work_item_waiting_for_person_postgres import _row
from tests.test_work_item_workspace_scope_postgres import (
    _make_agent,
    _make_user,
    _pointed_at_db,
    _temp_database,
)

pytestmark = pytest.mark.integration

_ASK = {
    "question": "Upgrade to the fixed version?",
    "options": [{"key": "approve", "label": "Approve"}, {"key": "decline", "label": "Decline"}],
    "recommendation": "approve",
}


@pytest.mark.asyncio
@pytest.mark.parametrize(("old", "new"), [("11.0.1", "11.0.8"), ("14.0.2", "14.0.6")])
async def test_a_stale_decision_answer_is_recorded_and_not_applied(
    monkeypatch: pytest.MonkeyPatch, old: str, new: str
) -> None:
    published: list[str] = []

    async def _publish(work_item_id: object, **_k: object) -> None:
        published.append(str(work_item_id))

    monkeypatch.setattr(wi_service, "publish_transition", _publish)
    writer = person_writer(is_admin=False)
    case_id = uuid.uuid4()
    async with _temp_database() as sessions:
        async with sessions() as session:
            person = await _make_user(session, email=f"stale-{old}@example.com")
            agent = await _make_agent(session)
            stale = _row(
                person,
                title="stale",
                owner_agent_id=agent.id,
                status="blocked",
                needs_human=True,
                blocked_reason="upgrade?",
                ask=_ASK,
                description="brief",
                correlation_key=f"ctem:evidence:{case_id}",
                payload={
                    decision_notes.FILED_FOR_KEY: old,
                    decision_recheck.STALE_KEY: True,
                    decision_notes.RETARGETED_TO_KEY: new,
                },
            )
            fresh = _row(
                person,
                title="fresh",
                owner_agent_id=agent.id,
                status="blocked",
                needs_human=True,
                blocked_reason="upgrade?",
                ask=_ASK,
                description="brief",
                correlation_key=f"ctem:remediation:{case_id}",
                payload={decision_notes.FILED_FOR_KEY: new},
            )
            session.add_all([stale, fresh])
            await session.commit()
            stale_id, fresh_id = str(stale.id), str(fresh.id)

        async with _pointed_at_db(sessions):
            uid = str(person.id)
            refused = await wi_service.answer_work_item(stale_id, user_id=uid, option="approve", writer=writer)
            answered = await wi_service.answer_work_item(fresh_id, user_id=uid, option="approve", writer=writer)

    assert refused is not None and answered is not None

    assert refused["status"] == "blocked"
    assert refused["needs_human"] is True
    assert refused["ask"] is not None
    answer = refused["payload"]["answer"]
    assert answer["option"] == "approve" and answer[decision_recheck.NOT_APPLIED_KEY] == retarget.NOT_APPLIED_STALE
    assert refused["payload"][decision_recheck.STALE_KEY] is True
    first_line = refused["description"].splitlines()[0]
    assert "not applied" in first_line and f"retargeted from {old} to {new}" in first_line
    assert stale_id not in published

    assert answered["status"] == "open"
    assert fresh_id in published
