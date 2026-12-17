"""An ask on a decision gate never strands the item (#4111).

* An owner whose only inbox filters the item out (its correlation prefix) gets
  a run: the item is not reopened into a queue nobody drains.
* It's solved on an item waiting for a decision with options is refused: the
  person picks an option on the card; nothing is written.
* Do it on such an item answers the ask's recommended option through
  ``answer_work_item``: the answer is recorded and the item reopens answered.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

import app.services.work_item as wi_service
from app.models.work_item import WorkItem
from app.services.company_managed_writes import agent_writer, person_writer
from tests.test_work_item_decision_finish_1719_postgres import _ASK, _asked
from tests.test_work_item_waiting_for_person_postgres import _row
from tests.test_work_item_workspace_scope_postgres import (
    _make_agent,
    _make_user,
    _pointed_at_db,
    _temp_database,
)

pytestmark = pytest.mark.integration


def _inbox(owner: Any, person: Any, prefix: str | None) -> SimpleNamespace:
    return SimpleNamespace(
        owner_agent_id=str(owner.id),
        user_id=str(person.id),
        writer=agent_writer(is_company_managed=False, agent_id=owner.id),
        correlation_prefix=prefix,
        priority_min=None,
        run_user_id=None,
        run_reads_items=False,
    )


@pytest.mark.asyncio
async def test_an_inbox_whose_prefix_leaves_the_item_out_is_skipped_for_a_run() -> None:
    writer = person_writer(is_admin=False)
    async with _temp_database() as sessions:
        async with sessions() as session:
            person = await _make_user(session, email="prefix@example.com")
            owner = await _make_agent(session, name="Loop desk")
            item = _row(
                person,
                title="gate",
                owner_agent_id=owner.id,
                status="blocked",
                description="brief",
                correlation_key="ctem:case:1:gate",
            )
            taken = _row(
                person,
                title="taken",
                owner_agent_id=owner.id,
                status="blocked",
                description="brief",
                correlation_key="dev:x",
            )
            session.add_all([item, taken])
            await session.commit()
            item_id, taken_id = str(item.id), str(taken.id)

        async with _pointed_at_db(sessions):
            uid = str(person.id)
            spawn = AsyncMock(return_value=object())
            inboxes = AsyncMock(return_value=[_inbox(owner, person, "dev:")])
            flows = AsyncMock(return_value=[])
            with (
                patch("app.services.sub_agent.create_sub_agent_task", spawn),
                patch.object(wi_service, "load_assignment_inboxes", inboxes),
                patch("app.services.flow_triggers.load_flow_work_item_inboxes", flows),
            ):
                sent = await wi_service.ask_work_item(item_id, user_id=uid, action="recheck", writer=writer)
                through_inbox = await wi_service.ask_work_item(taken_id, user_id=uid, action="recheck", writer=writer)
        async with sessions() as session:
            row = await session.get(WorkItem, uuid.UUID(item_id))
            assert row is not None
            status = row.status

    assert sent is not None and sent["via"] == "run"
    # The item keeps its state: the run takes it, no queue is asked to.
    assert status == "blocked"
    assert spawn.await_count == 1
    assert through_inbox is not None and through_inbox["via"] == "inbox"


@pytest.mark.asyncio
async def test_its_solved_on_a_decision_with_options_is_refused_and_writes_nothing() -> None:
    writer = person_writer(is_admin=False)
    async with _temp_database() as sessions:
        async with sessions() as session:
            person = await _make_user(session, email="solved@example.com")
            owner = await _make_agent(session, name="Gate desk")
            item = _asked(person, owner, "gate")
            session.add(item)
            await session.commit()
            item_id = str(item.id)
            before = item.description

        async with _pointed_at_db(sessions):
            uid = str(person.id)
            spawn = AsyncMock(return_value=object())
            with (
                patch("app.services.sub_agent.create_sub_agent_task", spawn),
                pytest.raises(wi_service.WorkItemAskRefusedError, match="pick an option on its card"),
            ):
                await wi_service.ask_work_item(item_id, user_id=uid, action="solved", writer=writer)
        async with sessions() as session:
            row = await session.get(WorkItem, uuid.UUID(item_id))
            assert row is not None
            status, needs_human, description, payload = row.status, row.needs_human, row.description, row.payload

    assert spawn.await_count == 0
    assert status == "blocked" and needs_human is True
    assert description == before
    assert "_ask" not in (payload or {})


@pytest.mark.asyncio
async def test_do_it_on_a_decision_answers_the_recommended_option() -> None:
    writer = person_writer(is_admin=False)
    async with _temp_database() as sessions:
        async with sessions() as session:
            person = await _make_user(session, email="doit@example.com")
            owner = await _make_agent(session, name="Gate desk")
            item = _asked(person, owner, "gate")
            unrecommended = _asked(person, owner, "open choice")
            unrecommended.ask = {**_ASK, "recommendation": None}
            session.add_all([item, unrecommended])
            await session.commit()
            item_id, open_id = str(item.id), str(unrecommended.id)

        async with _pointed_at_db(sessions):
            uid = str(person.id)
            spawn = AsyncMock(return_value=object())
            with patch("app.services.sub_agent.create_sub_agent_task", spawn):
                sent = await wi_service.ask_work_item(
                    item_id, user_id=uid, action="do", asked_by="Person", writer=writer
                )
                with pytest.raises(wi_service.WorkItemAskRefusedError, match="no recommended option"):
                    await wi_service.ask_work_item(open_id, user_id=uid, action="do", writer=writer)

    assert sent is not None
    assert sent["via"] == "answer"
    view = sent["item"]
    assert view["status"] == "open" and view["needs_human"] is False
    assert view["payload"]["answer"]["option"] == "ship"
    assert "ANSWERED by Person: [ship]" in view["description"].splitlines()[0]
    # The answer is the wake: no ask run. This owner has no decision consumer, so the one run
    # started is the answer's own fallback run of the owner for the item (#5996).
    from app.services.work_item_answer_consumers import FALLBACK_ORIGIN

    assert spawn.await_count == 1 and spawn.await_args is not None
    assert spawn.await_args.kwargs["extra_metadata"] == {"origin": FALLBACK_ORIGIN, "work_item_id": item_id}


def test_ask_answer_option_reads_the_decision() -> None:
    gate = SimpleNamespace(needs_human=True, ask=_ASK)
    assert wi_service.ask_answer_option(gate, "do") == "ship"
    assert wi_service.ask_answer_option(gate, "recheck") is None
    with pytest.raises(wi_service.WorkItemAskRefusedError):
        wi_service.ask_answer_option(gate, "solved")
    # No decision waiting: every action stays an ask.
    plain = SimpleNamespace(needs_human=None, ask=_ASK)
    assert wi_service.ask_answer_option(plain, "solved") is None
    assert wi_service.ask_answer_option(SimpleNamespace(needs_human=True, ask=None), "do") is None
