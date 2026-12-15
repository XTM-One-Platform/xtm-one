"""A decision answered on a person's behalf names its real actor (#2891).

A boot handoff (#2871) or a delegated agent (#2878) answers through the path a
click takes, as the person; the item trail says who acted: the note reads
"ANSWERED by <actor> on behalf of <person>" and ``payload.answer.actor`` names
it. A click carries no actor and its note is unchanged. The item is released to
its owner either way, so the waiting run still resumes.
"""

from __future__ import annotations

import app.services.work_item as wi_service
import pytest
from app.services.company_managed_writes import person_writer
from tests.test_work_item_decision_finish_1719_postgres import _asked
from tests.test_work_item_workspace_scope_postgres import (_make_agent,
                                                           _make_user,
                                                           _pointed_at_db,
                                                           _temp_database)

pytestmark = pytest.mark.integration


@pytest.mark.asyncio
async def test_an_answer_on_behalf_names_its_actor_and_a_click_does_not() -> None:
    writer = person_writer(is_admin=False)
    async with _temp_database() as sessions:
        async with sessions() as session:
            person = await _make_user(session, email="actor-2891@example.com")
            agent = await _make_agent(session)
            handed = _asked(person, agent, "handed")
            clicked = _asked(person, agent, "clicked")
            session.add_all([handed, clicked])
            await session.commit()
            handed_id, clicked_id = str(handed.id), str(clicked.id)

        async with _pointed_at_db(sessions):
            uid = str(person.id)
            by_handoff = await wi_service.answer_work_item(
                handed_id,
                user_id=uid,
                option="ship",
                answered_by="Person",
                acting_as="system:boot-handoff:k",
                writer=writer,
            )
            by_click = await wi_service.answer_work_item(
                clicked_id, user_id=uid, option="ship", answered_by="Person", writer=writer
            )

    assert by_handoff is not None and by_click is not None
    first = by_handoff["description"].splitlines()[0]
    assert "ANSWERED by system:boot-handoff:k on behalf of Person: [ship] Ship it" in first
    assert by_handoff["payload"]["answer"]["actor"] == "system:boot-handoff:k"
    assert by_handoff["payload"]["answer"]["answered_by"] == "Person"
    # Still released to its owner: the waiting run resumes as on a click.
    assert by_handoff["status"] == "open" and by_handoff["needs_human"] is False
    assert "ANSWERED by Person: [ship] Ship it" in by_click["description"].splitlines()[0]
    assert "actor" not in by_click["payload"]["answer"]
