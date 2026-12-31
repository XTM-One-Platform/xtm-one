# SPDX-License-Identifier: Apache-2.0

"""#7462 on PostgreSQL: a remediation card its agent withdrew unanswered never blocks the corrected card.

The real tools, end to end: decide_ctem_case_remediation files, complete_work_item and update_work_item cancel,
and the filing and the stall sweep read the same rows.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import String, cast, select

import app.models  # noqa: F401 - registers every mapper on Base.metadata
import app.services.work_item as wi_service
from app.models.assignment import AssignmentRun
from app.models.ctem_case import CtemCase, CtemCaseEvent, CtemCaseIssue
from app.models.organization import Organization
from app.models.work_item import WorkItem
from app.services.builtin_tools import build_ctem_case_tools
from app.services.builtin_tools.work_items import build_work_item_tools
from app.services.company_managed_writes import person_writer
from app.services.ctem.cases import cancel_holds, case_stall, risk_facts
from app.services.ctem.cases.case_routing import MAX_ASKS
from app.services.ctem.scoping import case_history
from app.services.work_item import WorkItemOrigin
from app.services.work_item_case_decision_fold import PLATFORM_CANCEL_KEY
from app.tools.base import ToolCall
from tests.scratch_database import ALL_TABLES, scratch_database
from tests.test_ctem_accept_card_close_6752_postgres import ISSUE, world
from tests.test_work_item_workspace_scope_postgres import _make_agent, _make_user, _pointed_at_db

__all__ = ["world"]  # the fixture that shows the case to the acting user

pytestmark = pytest.mark.integration

SUMMARY = "Port 22 of the portal is open to the internet, read by an active scan this morning."
FIRST = [
    {"key": "A", "label": "Close the port", "residual_risk": "none", "time_to_apply": "1 hour"},
    {"key": "B", "label": "Accept the risk", "residual_risk": "unchanged", "time_to_apply": "none"},
]
CORRECTED = [
    {"key": "A", "label": "Close the port", "residual_risk": "none", "time_to_apply": "1 hour"},
    {"key": "C", "label": "Restrict the port to the office", "residual_risk": "low", "time_to_apply": "2 hours"},
]


@dataclass
class Case:
    """One case and the agent that works it, on the database the services read."""

    sessions: Any
    id: uuid.UUID
    person: uuid.UUID
    agent: uuid.UUID

    @property
    def key(self) -> str:
        return f"ctem:remediation:{self.id}"

    async def run(self, *, context: dict[str, Any] | None = None, **values: Any) -> uuid.UUID:
        """A run of the agent, by default the loop started by an event of the case before the card exists."""
        run = AssignmentRun(
            id=uuid.uuid4(),
            agent_id=self.agent,
            user_id=self.person,
            status="running",
            trigger_context=context or {"type": "platform_event", "event": "ctem_case.opened"},
            **{"started_at": datetime.now(UTC) - timedelta(minutes=1), **values},
        )
        async with self.sessions() as session:
            session.add(run)
            await session.commit()
            return run.id

    async def decide(self, options: list[dict[str, Any]]) -> str:
        _defs, executor = build_ctem_case_tools(user_id=str(self.person), agent_id=str(self.agent))
        args = {"case_id": str(self.id), "summary": SUMMARY, "options": options, "recommendation": "A"}
        call = ToolCall(id=uuid.uuid4().hex, name="decide_ctem_case_remediation", arguments=args)
        return str((await executor.execute_tool(call)).content)

    async def file(self, options: list[dict[str, Any]]) -> str:
        said = json.loads(await self.decide(options))
        assert said["decided"] is False and "filed" not in said, said
        return str(said["decision_item_id"])

    async def tool(self, name: str, run_id: uuid.UUID | None, **args: Any) -> str:
        """A work-item tool of the agent: in its run, or in a chat turn when *run_id* is ``None``."""
        async with self.sessions() as session:
            _defs, executor = build_work_item_tools(
                session, str(self.person), str(self.agent), origin=WorkItemOrigin(run_id=run_id)
            )
            result = await executor.execute_tool(ToolCall(id=uuid.uuid4().hex, name=name, arguments=args))
            return str(result.content)

    async def cancel(self, item_id: str, run_id: uuid.UUID | None, *, by_update: bool = False) -> str:
        if by_update:
            return await self.tool("update_work_item", run_id, work_item_id=item_id, status="cancelled", note="wrong")
        return await self.tool("complete_work_item", run_id, work_item_id=item_id, status="cancelled", result="wrong")

    async def item(self, item_id: str) -> WorkItem:
        async with self.sessions() as session:
            found: WorkItem | None = await session.get(WorkItem, uuid.UUID(item_id))
            assert found is not None
            return found

    async def cancelled_by(self, item_id: str) -> Any:
        item = await self.item(item_id)
        assert item.status == "cancelled"
        return (item.payload or {}).get(cancel_holds.CANCELLED_BY_KEY)

    async def open_cards(self) -> list[WorkItem]:
        async with self.sessions() as session:
            rows = await session.scalars(
                select(WorkItem).where(WorkItem.correlation_key == self.key, WorkItem.status == "blocked")
            )
            return list(rows)

    async def add(self, kind: str, *, actor: str = "system", **values: Any) -> None:
        async with self.sessions() as session:
            session.add(CtemCaseEvent(case_id=self.id, actor=actor, kind=kind, at=datetime.now(UTC), **values))
            await session.commit()

    async def notes(self) -> str:
        async with self.sessions() as session:
            rows = await session.scalars(
                select(CtemCaseEvent.reason).where(CtemCaseEvent.case_id == self.id, CtemCaseEvent.kind == "note")
            )
            return "\n".join(str(r) for r in rows)

    async def readers(self) -> tuple[bool, bool]:
        """Whether the filing and the stall sweep each say the last cancel holds."""
        async with self.sessions() as session:
            case = await session.get(CtemCase, self.id)
            events = (await case_history.events_of(session, [self.id])).get(self.id, [])
            held = await risk_facts.held_decision(session, case, self.key, events)
            clause = case_stall._cancel_holds(cast(CtemCase.id, String))
            swept = await session.scalar(select(CtemCase.id).where(CtemCase.id == self.id, clause))
            return held is not None, swept is not None


@pytest.fixture
async def case(world: Any) -> AsyncIterator[Case]:
    now = datetime.now(UTC)
    async with scratch_database("ctemwithdrawn", tables=ALL_TABLES, extensions=("vector",)) as db:
        async with db.sessions() as session:
            org = Organization(id=uuid.uuid4(), name="Org", role="primary")
            session.add(org)
            await session.flush()
            row = CtemCase(
                organization_id=org.id,
                vertical="cyber",
                title="Close the open port of the portal",
                remediation_kind="close_exposure",
                keys=["k"],
                pinned_issues=[],
                state="analyzing",
                state_since=now - timedelta(days=2),
            )
            session.add(row)
            await session.flush()
            session.add(CtemCaseIssue(case_id=row.id, source=ISSUE.source, external_id=ISSUE.external_id, open=True))
            person = await _make_user(session, email="person@example.com", is_admin=True)
            agent = await _make_agent(session)
            await session.commit()
            world.org = org.id
            found = Case(db.sessions, row.id, person.id, agent.id)
        async with _pointed_at_db(db.sessions):
            yield found


@pytest.mark.parametrize("by_update", [False, True], ids=["complete", "update"])
async def test_the_corrected_card_is_filed_and_is_the_only_open_one(case: Case, by_update: bool) -> None:
    run = await case.run()
    first = await case.file(FIRST)
    await case.cancel(first, run, by_update=by_update)
    assert await case.cancelled_by(first) == cancel_holds.AGENT_WITHDREW
    assert await case.readers() == (False, False), "the sweep raises a case left with no decision"

    second = await case.file(CORRECTED)
    (card,) = await case.open_cards()
    assert str(card.id) == second != first
    assert [o["label"] for o in (card.ask or {})["options"]] == [o["label"] for o in CORRECTED]


@pytest.mark.parametrize(
    ("kind", "event"), [("retargeted", "ctem_case.retargeted"), ("signal", "ctem_signal.recorded")]
)
async def test_the_refile_the_platform_asks_for_is_filed(case: Case, kind: str, event: str) -> None:
    first = await case.file(FIRST)
    await case.add(kind)
    run = await case.run(context={"type": "platform_event", "event": event}, started_at=datetime.now(UTC))
    await case.cancel(first, run)
    await case.file(CORRECTED)
    assert len(await case.open_cards()) == 1


async def test_a_persons_cancel_holds_until_the_facts_change(case: Case) -> None:
    first = await case.file(FIRST)
    await wi_service.complete_work_item(
        first, user_id=str(case.person), status="cancelled", writer=person_writer(is_admin=False)
    )
    assert await case.cancelled_by(first) == cancel_holds.PERSON and await case.readers() == (True, True)
    said = await case.decide(CORRECTED)
    assert said.startswith("Refused:") and "a person's cancel holds" in said and await case.open_cards() == []
    await case.add("validation")
    assert await case.readers() == (False, False)
    await case.file(CORRECTED)


async def test_a_persons_answer_holds(case: Case) -> None:
    run = await case.run()
    first = await case.file(FIRST)
    await wi_service.answer_work_item(
        first, user_id=str(case.person), option="A", answered_by="Ada", writer=person_writer(is_admin=False)
    )
    await case.cancel(first, run)
    assert await case.cancelled_by(first) == cancel_holds.AGENT
    assert (await case.decide(CORRECTED)).startswith("Refused:")


async def test_a_cancel_from_a_chat_holds_and_the_refusal_names_the_way_out(case: Case) -> None:
    first = await case.file(FIRST)
    await case.cancel(first, None)
    assert await case.cancelled_by(first) == cancel_holds.AGENT and await case.readers() == (True, True)
    said = await case.decide(CORRECTED)
    assert "an agent cancelled it, and a person may have asked for that" in said and first in said


LATE = {"started_at": datetime(2100, 1, 1, tzinfo=UTC)}


@pytest.mark.parametrize(
    "values",
    [
        {"triggered_by": True},
        {"human_input_history": [{"response": "cancel it"}]},
        {"approval_decisions": {"c": {"decision": "approve"}}},
        {"context": {"type": "integration_event", "event": "new_message"}},
        {"context": {"type": "work_item"}, **LATE},
        {"context": {"type": "platform_event", "event": "work_item.note_added"}, **LATE},
        {
            "context": {"type": "platform_event", "event": "ctem_case.rescope_requested"},
            "trigger_payload": {"requested_by": "11111111-1111-4111-8111-111111111111"},
            **LATE,
        },
    ],
    ids=["started", "answered", "approved", "message", "inbox-later", "note-later", "rescope-asked"],
)
async def test_a_run_a_person_may_have_spoken_to_holds(case: Case, values: dict[str, Any]) -> None:
    given = dict(values)
    if given.pop("triggered_by", False):
        given["triggered_by_user_id"] = case.person
    run = await case.run(**given)
    first = await case.file(FIRST)
    await case.cancel(first, run)
    assert await case.cancelled_by(first) == cancel_holds.AGENT


async def test_a_child_run_of_a_chat_holds(case: Case) -> None:
    parent = await case.run(context={"type": "run_once"}, triggered_by_user_id=case.person)
    child = await case.run(parent_run_id=parent)
    first = await case.file(FIRST)
    await case.cancel(first, child)
    assert await case.cancelled_by(first) == cancel_holds.AGENT


@pytest.mark.parametrize("of_the_case", [True, False])
async def test_a_run_on_an_item_outside_the_case_holds(case: Case, of_the_case: bool) -> None:
    """A person's note on the item a run works reaches the run: only the items of the case record it."""
    async with case.sessions() as session:
        key = f"ctem:scope:{case.id}" if of_the_case else "dev:something"
        inbox = WorkItem(id=uuid.uuid4(), user_id=case.person, title="Inbox", status="claimed", correlation_key=key)
        session.add(inbox)
        await session.commit()
        item_id = str(inbox.id)
    run = await case.run(context={"type": "work_item"}, trigger_payload={"work_item_id": item_id})
    first = await case.file(FIRST)
    await case.cancel(first, run)
    assert await case.cancelled_by(first) == (cancel_holds.AGENT_WITHDREW if of_the_case else cancel_holds.AGENT)


@pytest.mark.parametrize("where", ["card", "case"])
async def test_a_word_a_person_wrote_since_the_filing_holds(case: Case, where: str) -> None:
    run = await case.run()
    first = await case.file(FIRST)
    if where == "card":
        await wi_service.update_work_item(
            first, user_id=str(case.person), note="drop this", writer=person_writer(is_admin=False)
        )
    else:
        await case.add("note", actor=str(case.person), reason="drop the decision")
    await case.cancel(first, run)
    assert await case.cancelled_by(first) == cancel_holds.AGENT


async def test_a_card_cancelled_before_the_upgrade_holds_and_is_reopened(case: Case) -> None:
    run = await case.run()
    first = await case.file(FIRST)
    await case.cancel(first, run)
    async with case.sessions() as session:
        item = await session.get(WorkItem, uuid.UUID(first))
        item.payload = {k: v for k, v in item.payload.items() if k not in cancel_holds._MARKS}
        await session.commit()
    assert await case.readers() == (True, True)
    said = await case.decide(CORRECTED)
    assert "who cancelled it is not recorded" in said and f"reopen work item {first}" in said

    ask = {
        "question": "Which remediation do we apply to the open port of the portal?",
        "context": SUMMARY,
        "options": [
            {"key": "A", "label": "Close the port", "effect": "Nobody reaches it from the internet."},
            {"key": "C", "label": "Restrict the port to the office", "effect": "Only the office reaches it."},
        ],
        "recommendation": "A",
    }
    said = await case.tool("update_work_item", run, work_item_id=first, status="open", needs_human=True, ask=ask)
    assert "status: blocked" in said, said
    (card,) = await case.open_cards()
    assert str(card.id) == first and [o["key"] for o in (card.ask or {})["options"]] == ["A", "C"]


async def test_a_second_call_on_an_open_card_says_nothing_was_filed(case: Case) -> None:
    first = await case.file(FIRST)
    said = json.loads(await case.decide(CORRECTED))
    assert said["filed"] is False and said["decision_item_id"] == first
    assert [o["label"] for o in said["open_card_options"]] == [o["label"] for o in FIRST]
    assert "Restrict the port to the office" not in await case.notes(), "the history lists what the card shows"
    assert len(await case.open_cards()) == 1


async def test_a_withdrawn_card_is_not_reopened_beside_its_replacement(case: Case) -> None:
    run = await case.run()
    first = await case.file(FIRST)
    await case.cancel(first, run)
    second = await case.file(CORRECTED)
    said = await case.tool("update_work_item", run, work_item_id=first, status="open")
    assert said.startswith("Error:") and second in said
    assert (await case.item(first)).status == "cancelled" and len(await case.open_cards()) == 1


async def test_the_withdrawals_are_bounded_until_the_facts_change(case: Case) -> None:
    run = await case.run()
    for _ in range(MAX_ASKS):
        card = await case.file(FIRST)
        await case.cancel(card, run)
        assert await case.cancelled_by(card) == cancel_holds.AGENT_WITHDREW
    last = await case.file(FIRST)
    said = await case.cancel(last, run)
    assert said.startswith("Error:") and "this card stays open" in said
    item = await case.item(last)
    assert item.status == "blocked" and item.needs_human is True, "the person keeps the decision"
    await case.add("validation")
    await case.cancel(last, run)
    assert await case.cancelled_by(last) == cancel_holds.AGENT_WITHDREW


async def test_an_agent_cannot_write_who_cancelled(case: Case) -> None:
    first = await case.file(FIRST)
    forged = {cancel_holds.CANCELLED_BY_KEY: cancel_holds.AGENT_WITHDREW, "kept": 1}
    await wi_service.update_work_item(
        first, user_id=str(case.person), payload=forged, writer=person_writer(is_admin=False)
    )
    payload = (await case.item(first)).payload or {}
    assert payload["kept"] == 1 and cancel_holds.CANCELLED_BY_KEY not in payload


@pytest.mark.parametrize(
    ("marks", "holds"),
    [
        ({}, True),
        ({cancel_holds.CANCELLED_BY_KEY: cancel_holds.PERSON}, True),
        ({cancel_holds.CANCELLED_BY_KEY: cancel_holds.AGENT}, True),
        ({cancel_holds.CANCELLED_BY_KEY: cancel_holds.AGENT_WITHDREW}, False),
        ({PLATFORM_CANCEL_KEY: "1"}, False),
        ({"agent_not_in_use": True}, False),
    ],
    ids=["unmarked", "person", "agent", "withdrew", "platform", "not-in-use"],
)
async def test_the_filing_and_the_sweep_read_one_rule(case: Case, marks: dict[str, Any], holds: bool) -> None:
    now = datetime.now(UTC)
    async with case.sessions() as session:
        session.add(
            WorkItem(
                user_id=case.person,
                title="Decision",
                status="cancelled",
                correlation_key=case.key,
                completed_at=now,
                payload=marks,
            )
        )
        await session.commit()
    assert await case.readers() == (holds, holds)
