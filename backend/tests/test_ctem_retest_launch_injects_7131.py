"""A re-test that joins an open launch approval keeps its injects, and nobody approves what the card did not show (#7131)."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import HTTPException
from sqlalchemy import select

import app.models  # noqa: F401 - registers every mapper on Base.metadata
from app.agents.openaev_detection_desk import LAUNCH_PREFIX
from app.models import decision_hooks
from app.models.chat import Conversation, Message
from app.models.decision import Decision
from app.models.user import User
from app.models.work_item import WorkItem
from app.services import decision_router, work_item_chat_answer
from app.services import work_item as wi
from app.services.builtin_tools import build_work_item_tools
from app.services.company_managed_writes import person_writer
from app.services.ctem.validation import retest_launches as launches
from app.services.decision_ask import card_revision, full_context
from app.tools.base import ToolCall
from tests.scratch_database import ALL_TABLES, scratch_database
from tests.test_work_item_workspace_scope_postgres import _make_agent, _make_user, _pointed_at_db

KEY = f"{LAUNCH_PREFIX}scenario-s:asset-h"
NOW = datetime(2026, 12, 28, 12, 0, tzinfo=UTC)


def _ask(context: str = "The remediation was answered done.") -> dict[str, Any]:
    return {
        "question": "Re-run scenario S on host H to re-test the gap?",
        "context": context,
        "options": [{"key": "approve", "label": "Approve"}, {"key": "reject", "label": "Reject"}],
        "recommendation": "approve",
    }


def _payload(n: int, **injects: Any) -> dict[str, Any]:
    return {"retest_ids": [f"r{n}"], "gap_keys": [f"g{n}"], **injects}


# --- The payload --------------------------------------------------------------------------------


def test_two_filings_that_name_their_injects_keep_the_union() -> None:
    merged = launches.merged_payload(_payload(1, inject_ids=["i1"]), _payload(2, inject_ids=["i2", "i1"]))
    assert merged == {"retest_ids": ["r1", "r2"], "gap_keys": ["g1", "g2"], "inject_ids": ["i1", "i2"]}


@pytest.mark.parametrize("named_first", [True, False], ids=["named_then_none", "none_then_named"])
def test_a_filing_without_injects_never_narrows_the_launch(named_first: bool) -> None:
    """A launch without ``inject_ids`` runs the whole scenario: the named few would leave a re-test out."""
    named, unnamed = _payload(1, inject_ids=["i1"]), _payload(2)
    merged = launches.merged_payload(*((named, unnamed) if named_first else (unnamed, named)))
    assert "inject_ids" not in merged and "approved_inject_ids" not in merged
    assert merged[launches.NAMED_INJECTS_KEY] == ["i1"]
    assert merged[launches.INJECTS_INCOMPLETE_KEY] is True
    # A third filing that names its own does not turn the partial list into the launch's list.
    third = launches.merged_payload(merged, _payload(3, inject_ids=["i3"]))
    assert "inject_ids" not in third and third[launches.NAMED_INJECTS_KEY] == ["i1", "i3"]


@pytest.mark.parametrize(
    ("first", "second"), [("inject_ids", "approved_inject_ids"), ("approved_inject_ids", "inject_ids")]
)
def test_mixed_list_names_hold_the_union_under_both(first: str, second: str) -> None:
    merged = launches.merged_payload(_payload(1, **{first: ["i1"]}), _payload(2, **{second: ["i2"]}))
    assert merged["inject_ids"] == merged["approved_inject_ids"] == ["i1", "i2"]
    assert launches.named_injects(merged) == ["i1", "i2"]


def test_a_filing_that_used_the_second_name_alone_is_readable_under_the_first() -> None:
    merged = launches.merged_payload(_payload(1, approved_inject_ids=["i1"]), _payload(2, approved_inject_ids=["i2"]))
    assert merged["inject_ids"] == ["i1", "i2"]


def test_the_same_re_test_filed_again_without_its_injects_changes_nothing() -> None:
    kept = _payload(1, inject_ids=["i1"])
    assert launches.merged_payload(kept, _payload(1)) == kept


# --- The card -----------------------------------------------------------------------------------


def _keeper(**values: Any) -> Any:
    fields = {"title": "Re-test gap 1 on host H", "description": "Re-test of gap 1.", "ask": _ask()}
    return SimpleNamespace(**{**fields, "payload": _payload(1, inject_ids=["i1"]), "last_activity_at": None, **values})


def test_the_card_names_the_added_tests_in_words_and_counts_them() -> None:
    keeper = _keeper()
    leaked = "3f2b8c1e-5d6a-4b7c-8d9e-0a1b2c3d4e5f"
    launches._absorb(keeper, f"Re-test credential dumping on host H ({leaked})", _payload(2, inject_ids=["i2"]), NOW)
    context = keeper.ask["context"]
    assert context == (
        "The remediation was answered done. Added to this approval: Re-test credential dumping on host H. "
        "The run launches 2 tests. One run re-tests 2 gaps."
    )
    launches._absorb(keeper, "Re-test lateral movement on host H", _payload(3, inject_ids=["i3"]), NOW)
    context = keeper.ask["context"]
    assert context.count("Added to this approval") == 1
    assert "credential dumping on host H; Re-test lateral movement on host H." in context
    assert context.endswith("The run launches 3 tests. One run re-tests 3 gaps.")
    assert card_revision(keeper.ask) == 2


def test_the_card_says_when_the_number_of_tests_is_not_known() -> None:
    keeper = _keeper()
    launches._absorb(keeper, "Re-test gap 2 on host H", _payload(2), NOW)
    assert "does not list its tests, so the run may launch every test of the scenario." in keeper.ask["context"]


def test_a_long_card_keeps_its_cap_and_what_was_added() -> None:
    keeper = _keeper(ask=_ask("A long reason to run it again. " * 25))
    whole = keeper.ask["context"].strip()
    for n in range(2, 12):
        title = f"Re-test number {n} of a technique with a rather long name on host H"
        launches._absorb(keeper, title, _payload(n, inject_ids=[f"i{n}"]), NOW)
        assert len(keeper.ask["context"]) <= 800
    context = keeper.ask["context"]
    assert "Added to this approval: Re-test number 2" in context and " more." in context
    assert context.endswith("The run launches 11 tests. One run re-tests 11 gaps.")
    # What the card cut stays readable, once.
    assert full_context(keeper.ask).startswith(whole)
    assert full_context(keeper.ask).count("Added to this approval") == 1


def test_the_same_re_test_filed_twice_leaves_the_card_as_it_was_read() -> None:
    keeper = _keeper()
    before = dict(keeper.ask)
    launches._absorb(keeper, "Re-test gap 1 on host H", _payload(1), NOW)
    assert keeper.ask == before and card_revision(keeper.ask) == 0


def test_a_card_its_agent_rewrites_after_a_join_still_says_what_it_covers() -> None:
    keeper = _keeper()
    launches._absorb(keeper, "Re-test gap 2 on host H", _payload(2, inject_ids=["i2"]), NOW)
    rewritten = launches.rewritten_card(keeper.ask, _ask("A new reason."), keeper.payload, keeper.description)
    assert rewritten["context"].startswith("A new reason. Added to this approval: Re-test gap 2 on host H.")
    assert card_revision(rewritten) == 1
    # A card nothing joined is its agent's own.
    assert launches.rewritten_card(_ask(), _ask("New."), {}, "") == _ask("New.")


# --- The answer to the agent --------------------------------------------------------------------


async def _created(monkeypatch: pytest.MonkeyPatch, payload: dict[str, Any], dedupe_by: str) -> str:
    async def _found(**_kwargs: Any) -> dict[str, Any]:
        item = {"id": str(uuid.uuid4()), "title": "Re-test gap 1", "status": "blocked", "payload": payload}
        return {**item, "deduplicated": True, "dedupe_by": dedupe_by}

    monkeypatch.setattr(wi, "create_work_item", _found)
    _, executor = build_work_item_tools(SimpleNamespace(), str(uuid.uuid4()), str(uuid.uuid4()))  # type: ignore[arg-type]
    call = ToolCall(id="c", name="create_work_item", arguments={"title": "Re-test gap 2", "correlation_key": KEY})
    return str((await executor.execute_tool(call)).content)


async def test_the_join_is_answered_as_joined_with_the_merged_lists(monkeypatch: pytest.MonkeyPatch) -> None:
    merged = launches.merged_payload(_payload(1, inject_ids=["i1"]), _payload(2, inject_ids=["i2"]))
    said = await _created(monkeypatch, merged, "retest_launch")
    assert "Joined" in said and "Not created" not in said and "update it" not in said
    for line in ("retest_ids: r1, r2", "gap_keys: g1, g2", "inject_ids: i1, i2"):
        assert line in said


async def test_the_join_says_when_the_injects_are_not_all_known(monkeypatch: pytest.MonkeyPatch) -> None:
    merged = launches.merged_payload(_payload(1, inject_ids=["i1"]), _payload(2))
    said = await _created(monkeypatch, merged, "retest_launch")
    assert "inject_ids: not set" in said and "runs the whole scenario" in said and "Named so far" in said


async def test_every_other_deduplicated_item_keeps_its_answer(monkeypatch: pytest.MonkeyPatch) -> None:
    said = await _created(monkeypatch, {}, "key")
    assert "Not created" in said and "Joined" not in said


# --- The person's answer (PostgreSQL) -----------------------------------------------------------


@pytest.fixture
async def world() -> AsyncIterator[SimpleNamespace]:
    """An approval waiting on its person, filed for the first re-test."""
    decision_hooks._HAS_TABLE.clear()
    async with scratch_database("ctemretestinjects", tables=ALL_TABLES, extensions=("vector",)) as db:
        async with db.sessions() as session:
            person = await _make_user(session, email="person@example.com")
            agent = await _make_agent(session)
            item = WorkItem(
                id=uuid.uuid4(),
                user_id=person.id,
                owner_agent_id=agent.id,
                title="Re-test gap 1 on host H",
                description="Re-test of gap 1.",
                correlation_key=KEY,
                status="blocked",
                needs_human=True,
                waits_for_user_id=person.id,
                ask=_ask(),
                payload=_payload(1, inject_ids=["i1"]),
            )
            session.add(item)
            await session.commit()
            ids = SimpleNamespace(sessions=db.sessions, person=person.id, agent=agent.id, item=item.id)
        async with _pointed_at_db(db.sessions):
            yield ids
    decision_hooks._HAS_TABLE.clear()


async def _join(session: Any, ids: SimpleNamespace, n: int = 2) -> Any:
    return await launches.join_open_launch(
        session,
        correlation_key=KEY,
        user_id=ids.person,
        owner_agent_id=ids.agent,
        workspace_id=None,
        title=f"Re-test gap {n} on host H",
        payload=_payload(n, inject_ids=[f"i{n}"]),
        now=datetime.now(UTC),
    )


async def _answer(ids: SimpleNamespace, *, revision: int | None, raw_id: str | None = None) -> dict[str, Any]:
    async with ids.sessions() as session:
        person = await session.get(User, ids.person)
        result = await decision_router.answer_decision(
            session, raw_id or f"work_item:{ids.item}", person, option="approve", ask_revision=revision
        )
        await session.commit()
        return result


async def _read(ids: SimpleNamespace) -> tuple[Any, list[Decision]]:
    async with ids.sessions() as session:
        rows = await session.scalars(
            select(Decision).where(Decision.source_id == ids.item).order_by(Decision.created_at)
        )
        return await session.get(WorkItem, ids.item), list(rows)


@pytest.mark.integration
async def test_a_click_on_the_card_read_before_a_join_approves_nothing(world: SimpleNamespace) -> None:
    async with world.sessions() as session:
        assert (await _join(session, world)).id == world.item
        await session.commit()
    item, rows = await _read(world)
    assert item.payload["inject_ids"] == ["i1", "i2"]
    # The row a sent card or link names is closed; the new one shows what was added, asked since the first.
    assert [r.status for r in rows] == ["cancelled", "open"]
    assert rows[1].created_at - rows[0].created_at == timedelta(microseconds=1)
    assert "Added to this approval: Re-test gap 2 on host H." in rows[1].ask["context"]
    with pytest.raises(HTTPException) as refused:
        await _answer(world, revision=0)
    assert refused.value.status_code == 409 and "changed since you read it" in str(refused.value.detail)
    item, _ = await _read(world)
    assert item.needs_human is True and "answer" not in item.payload
    # The card as it is now takes the answer, and the latest row is the answered one.
    await _answer(world, revision=1)
    item, rows = await _read(world)
    assert item.payload["answer"]["option"] == "approve" and item.payload["inject_ids"] == ["i1", "i2"]
    assert [r.status for r in rows] == ["cancelled", "answered"]


@pytest.mark.integration
async def test_do_it_on_the_card_read_before_a_join_approves_nothing(world: SimpleNamespace) -> None:
    """Do it answers the recommended option: it is held to the card that was read, as a click on the option is."""
    async with world.sessions() as session:
        await _join(session, world)
        await session.commit()

    async def _do_it(revision: int) -> Any:
        return await wi.ask_work_item(
            str(world.item),
            user_id=str(world.person),
            action="do",
            writer=person_writer(is_admin=False, user_id=world.person),
            ask_revision=revision,
        )

    with pytest.raises(wi.WorkItemAskRefusedError, match="changed since you read it"):
        await _do_it(0)
    item, _ = await _read(world)
    assert item.needs_human is True and "answer" not in item.payload
    assert (await _do_it(1))["via"] == "answer"
    item, _ = await _read(world)
    assert item.payload["answer"]["option"] == "approve"


@pytest.mark.integration
async def test_an_answer_that_waits_on_a_join_reads_the_joined_card(world: SimpleNamespace) -> None:
    """The join holds the row; the click given meanwhile is decided on the card the join wrote."""
    async with world.sessions() as session:
        await _join(session, world)
        await session.flush()
        click = asyncio.create_task(_answer(world, revision=0))
        done, _ = await asyncio.wait({click}, timeout=1)
        assert not done, "the answer waits for the join's lock"
        await session.commit()
    with pytest.raises(HTTPException) as refused:
        await click
    assert refused.value.status_code == 409


@pytest.mark.integration
async def test_a_join_after_the_answer_files_a_new_approval(world: SimpleNamespace) -> None:
    await _answer(world, revision=0)
    async with world.sessions() as session:
        assert await _join(session, world) is None
    item, _ = await _read(world)
    assert item.payload["inject_ids"] == ["i1"]


@pytest.mark.integration
async def test_words_written_in_chat_before_a_join_do_not_approve_what_was_added(world: SimpleNamespace) -> None:
    async with world.sessions() as session:
        conversation = Conversation(id=uuid.uuid4(), user_id=world.person, agent_id=world.agent, channel="web")
        session.add(conversation)
        await session.flush()
        cid = conversation.id
        early = datetime.now(UTC) - timedelta(minutes=5)
        session.add(Message(conversation_id=cid, role="user", content="yes, run it", sequence=1, created_at=early))
        await session.commit()
    async with world.sessions() as session:
        await _join(session, world)
        await session.commit()

    async def _record(quote: str) -> dict[str, Any]:
        return await work_item_chat_answer.answer_in_conversation(
            work_item_id=str(world.item),
            agent_id=str(world.agent),
            user_id=str(world.person),
            conversation_id=str(cid),
            quote=quote,
            option="approve",
        )

    with pytest.raises(work_item_chat_answer.ChatAnswerRefusedError, match="more was added"):
        await _record("yes, run it")
    async with world.sessions() as session:
        late = datetime.now(UTC) + timedelta(seconds=5)
        session.add(Message(conversation_id=cid, role="user", content="yes, run both", sequence=2, created_at=late))
        await session.commit()
    assert (await _record("yes, run both"))["payload"]["answer"]["option"] == "approve"


@pytest.mark.integration
async def test_folding_leaves_an_approval_being_answered_to_the_next_pass(world: SimpleNamespace) -> None:
    async with world.sessions() as session:
        twin = WorkItem(
            user_id=world.person,
            owner_agent_id=world.agent,
            title="Re-test gap 2 on host H",
            correlation_key=KEY,
            status="blocked",
            needs_human=True,
            waits_for_user_id=world.person,
            ask=_ask(),
            payload=_payload(2, inject_ids=["i2"]),
            created_at=datetime.now(UTC) + timedelta(minutes=1),
        )
        session.add(twin)
        await session.commit()
    async with world.sessions() as answering, world.sessions() as folding:
        await answering.execute(select(WorkItem).where(WorkItem.id == world.item).with_for_update())
        assert await launches.fold_open_launches(folding) == 0
        await folding.commit()
        await answering.rollback()
        assert await launches.fold_open_launches(folding) == 1
        await folding.commit()
    item, _ = await _read(world)
    assert item.payload["inject_ids"] == ["i1", "i2"]
