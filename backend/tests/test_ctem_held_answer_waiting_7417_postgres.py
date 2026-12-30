# SPDX-License-Identifier: Apache-2.0

"""#7417 on PostgreSQL: a decision whose answer is held leaves every waiting list while an agent can settle it.

Every list is read each time and must agree: the bell, the home count, "Waiting for me" (rows, count, status and
owner counts), "Waiting for you", the row's own mark and the graph's. With no agent able to run, the decision
stays the person's.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from types import SimpleNamespace
from typing import Any

import pytest

import app.services.work_item as wi_service
from app.models.ctem_case import CtemCase
from app.models.user import User
from app.models.work_item import WorkItem
from app.services import agentic_gate, decision_ai_gate, decision_inbox, work_item_context, work_item_graph
from app.services.company_managed_writes import person_writer
from app.services.ctem.cases import case_publish, cases_store
from app.services.ctem.reporting import case_waits
from app.services.decision_cards import held_answer_key
from tests import test_ctem_held_close_6580_postgres as held_close
from tests.scratch_database import ALL_TABLES, scratch_database
from tests.test_work_item_workspace_scope_postgres import _pointed_at_db

pytestmark = pytest.mark.integration

ASK = {
    "question": "Close as not relevant?",
    "context": "Two signals joined.",
    "options": [
        {"key": "approve", "label": "Approve", "effect": "The fix starts."},
        {"key": "close_not_relevant", "label": "Close not relevant", "effect": "The case closes."},
        {"key": "later", "label": "Later", "effect": "Nothing runs.", "keeps_waiting": True},
    ],
    "recommendation": "approve",
}
EVIDENCE = held_close._held("s1", "s2")
TARGET = {"stale_target": True, "filed_for_version": "1.0", "retargeted_to": "2.0"}


class _World:
    def __init__(self, sessions: Any, org: uuid.UUID, case: uuid.UUID, person: uuid.UUID, item: uuid.UUID) -> None:
        self.sessions, self.org, self.case, self.person, self.item = sessions, org, case, person, item

    async def answer(self, option: str = "close_not_relevant") -> dict[str, Any]:
        writer = person_writer(is_admin=False)
        view = await wi_service.answer_work_item(str(self.item), user_id=str(self.person), option=option, writer=writer)
        assert view is not None and view["needs_human"] is True
        return dict(view)

    async def store(self, **values: Any) -> None:
        async with self.sessions() as session:
            item = await session.get(WorkItem, self.item)
            for name, value in values.items():
                setattr(item, name, value)
            await session.commit()

    async def waiting(self) -> bool:
        """Whether the decision waits for the person: every list is read, and they must all agree."""
        user = str(self.person)
        me: dict[str, Any] = {"user_id": user, "waiting_for_me": True}
        notice = await wi_service.work_items_waiting_for_person(user_id=user)
        bell = await wi_service.list_work_items_waiting_for_person(user_id=user, limit=20)
        rows = await wi_service.list_work_items(**me, open_only=True, limit=20)
        every = await wi_service.list_work_items(user_id=user, limit=20)
        async with self.sessions() as session:
            person = await session.get(User, self.person)
            inbox = await decision_inbox.waiting_for(session, person)
        described = await work_item_context.describe_work_items(every, viewer=person)
        graph = await work_item_graph.read_graph(user_id=user, viewer=person, filters={"open_only": True})
        mine = str(self.item)
        assert notice["count"] == len(bell) == len(rows) == len(inbox["items"]), "the lists and the count agree"
        read = {
            "notice": mine in {row["id"] for row in notice["items"]},
            "bell": mine in {row["id"] for row in bell},
            "filter": mine in {row["id"] for row in rows},
            "count": await wi_service.count_work_items(**me, open_only=True) == 1,
            "status": sum((await wi_service.count_work_items_by_status(**me)).values()) == 1,
            "owner": sum(n for _, n in await wi_service.count_work_items_by_owner(**me)) == 1,
            "inbox": mine in {row["source_id"] for row in inbox["items"]},
            "row": next(d["context"]["waits_for_you"] for d in described if d["id"] == mine),
            "graph": next(n["waits_for_you"] for n in graph["nodes"] if n["id"] == mine),
        }
        assert len(set(read.values())) == 1, read
        return bool(read["bell"])

    async def waits_on(self) -> str:
        async with self.sessions() as session:
            case = await session.get(CtemCase, self.case)
            row = {"id": str(case.id), "state": "waiting_decision", "owner_user_id": str(self.person)}
            await case_waits.with_waits(session, [row], self.org, catch_up_read=True)
        return str(row["waits_on"]["kind"])  # type: ignore[index]


@pytest.fixture
def ai(monkeypatch: pytest.MonkeyPatch) -> dict[str, str | None]:
    state: dict[str, str | None] = {"refusal": None}

    async def refusal(_db: Any) -> str | None:
        return state["refusal"]

    monkeypatch.setattr(decision_ai_gate, "platform_refusal", refusal)
    return state


@pytest.fixture
async def world(monkeypatch: pytest.MonkeyPatch, ai: dict[str, str | None]) -> AsyncIterator[_World]:
    async def on(_db: Any) -> dict[str, Any]:
        return {"on": True, "reason": None}

    async def publish(_events: Any) -> int:
        return 0

    monkeypatch.setattr(decision_inbox, "inbox_switch", on)
    monkeypatch.setattr(case_publish, "publish_pending", publish)
    org = uuid.uuid4()
    async with scratch_database("heldwaiting", tables=ALL_TABLES, extensions=("vector",)) as db:
        async with db.sessions() as session:
            case = await held_close._case(session, held_close._signal(org, "1"))
            case.fixed_version = "2.0"
            person, item = await held_close._decision(session, case, ask=ASK)
            await session.commit()
            found = _World(db.sessions, org, case.id, person.id, item.id)
        async with _pointed_at_db(db.sessions):
            yield found


@pytest.mark.parametrize(("payload", "reason"), [(EVIDENCE, "stale_evidence"), (TARGET, "stale_target")])
async def test_a_held_answer_leaves_every_list_and_a_new_ask_brings_the_item_back(
    world: _World, payload: dict[str, Any], reason: str
) -> None:
    await world.store(payload=payload)
    assert await world.waiting() is True
    assert await world.waits_on() == "decision", "a stale card nobody answered is still the person's"
    view = await world.answer()
    assert view["answer_warning"] == reason and "answer_warning_ai_off" not in view
    assert await world.waiting() is False
    assert await world.waits_on() != "decision"

    again = {**ASK, "question": "The case was checked again: close it?"}
    await wi_service.update_work_item(
        str(world.item), user_id=str(world.person), ask=again, writer=person_writer(is_admin=False)
    )
    assert await world.waiting() is True
    # The platform applies the answer later: nothing comes back.
    await world.store(needs_human=False, status="done")
    assert (await wi_service.work_items_waiting_for_person(user_id=str(world.person)))["count"] == 0


async def test_an_answer_that_asks_for_another_scope_still_waits_for_the_person(world: _World) -> None:
    answer = {"option": "close_not_relevant", "answered_at": "2026-12-30T09:00:00Z", "not_applied": "rescope_requested"}
    await world.store(payload={"answer": answer})
    assert await world.waiting() is True
    assert await world.waits_on() == "decision"


async def test_a_keeps_waiting_answer_is_marked_the_same_on_the_list_the_graph_and_the_filter(world: _World) -> None:
    await world.answer("later")
    assert await world.waiting() is False


async def test_a_second_decision_of_the_case_still_names_the_person(world: _World) -> None:
    await world.store(payload=EVIDENCE)
    await world.answer()
    assert await world.waits_on() != "decision"
    async with world.sessions() as session:
        session.add(
            WorkItem(
                user_id=world.person,
                title="Scope",
                status="blocked",
                needs_human=True,
                ask=ASK,
                payload=EVIDENCE,
                correlation_key=f"ctem:scope:{world.case}",
            )
        )
        await session.commit()
    assert await world.waits_on() == "decision", "outdated by the signal, and nobody answered it"
    assert (await wi_service.work_items_waiting_for_person(user_id=str(world.person)))["count"] == 1


@pytest.mark.parametrize("code", [agentic_gate.AI_DISABLED_CODE, agentic_gate.LICENSE_REQUIRED_CODE])
@pytest.mark.parametrize("payload", [EVIDENCE, TARGET])
async def test_with_no_agent_able_to_run_the_held_answer_stays_the_persons(
    world: _World, ai: dict[str, str | None], payload: dict[str, Any], code: str
) -> None:
    ai["refusal"] = code
    await world.store(payload=payload)
    view = await world.answer()
    assert view["answer_warning_ai_off"] is True and held_answer_key(view) == "card_answer_held"
    assert await world.waiting() is True
    assert await world.waits_on() == "decision"
    async with world.sessions() as session:
        person = await session.get(User, world.person)
        [row] = (await decision_inbox.waiting_for(session, person))["items"]
    assert row["held_answer"]["ai_off"] is True

    ai["refusal"] = None
    assert await world.waiting() is False, "AI is back: the loop settles it"
    ai["refusal"] = code
    assert await world.waiting() is True
    async with world.sessions() as session:
        case = await session.get(CtemCase, world.case)
        await cases_store.update_case(
            session,
            case,
            actor=str(world.person),
            actor_kind="user",
            state="resolved",
            resolution_kind="dismissed",
            reason="Not ours",
        )
        await session.commit()
        item = await session.get(WorkItem, world.item)
        assert item.status == "cancelled", "dismissed from the case page, the card closes with it"
    assert (await wi_service.work_items_waiting_for_person(user_id=str(world.person)))["count"] == 0


async def test_an_unreadable_answer_never_hides_the_item(world: _World) -> None:
    unreadable: list[Any] = [{"answer": "x"}, {"answer": {"not_applied": None}}, [], None]
    for payload in unreadable:
        await world.store(payload=payload)
        assert await world.waiting() is True, payload


def test_the_chat_notice_says_the_recheck_only_while_an_agent_may_run() -> None:
    held = SimpleNamespace(result={"answer_warning": "stale_evidence"})
    assert held_answer_key(held.result) == "card_answer_held_stale_evidence"
    assert held_answer_key({**held.result, "answer_warning_ai_off": True}) == "card_answer_held"
