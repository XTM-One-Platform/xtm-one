"""Demo copies reset to a pending gate (#3517): scoping, mobilize and a validation launch approval."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import app.models  # noqa: F401 - registers every mapper on Base.metadata
import pytest
from app.models.ctem_case import CtemCase, CtemCaseEvent
from app.models.organization import Organization
from app.models.user import User
from app.models.work_item import WorkItem
from app.services import ctem_case_demo as demo
from app.services import ctem_cases_store as store
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from tests.scratch_database import ALL_TABLES, scratch_database

NOW = datetime(2026, 12, 2, 9, 0, tzinfo=UTC)


# -- pure ------------------------------------------------------------------------------------------


def test_a_reset_name_is_one_of_three_gates() -> None:
    assert demo.reset_gate_key("mobilize") == "ctem.mobilize"
    assert demo.reset_gate_key(" Scoping ") == "ctem.scoping.not_relevant"
    assert demo.reset_gate_key("validation") == "ctem.validation.non_readonly"
    assert demo.reset_gate_key("ctem.mobilize") == "ctem.mobilize"
    assert demo.reset_gate_key("") is None and demo.reset_gate_key(None) is None
    with pytest.raises(demo.ResetGateError):
        demo.reset_gate_key("remediation")


def _event(kind: str, frm: str | None = None, to: str | None = None) -> SimpleNamespace:
    return SimpleNamespace(kind=kind, from_value=frm, to_value=to)


def test_the_history_stops_before_the_last_wait_on_the_gate() -> None:
    events = [
        _event("created"),
        _event("gate", "ctem.mobilize", "waited"),
        _event("gate", "ctem.mobilize", "answered"),
        _event("gate", "ctem.mobilize", "waited"),
        _event("gate", "ctem.mobilize", "answered"),
        _event("ticket"),
    ]
    assert demo.reset_cut(events, "ctem.mobilize") == 3
    assert demo.reset_cut([events[0], _event("gate", "ctem.mobilize", "passed_automatically")], "ctem.mobilize") == 1
    assert demo.reset_cut(events, "ctem.scoping.not_relevant") == len(events)


def test_the_answer_replays_the_step_the_gate_leads_to() -> None:
    closed = SimpleNamespace(state="resolved", resolution_kind="not_relevant")
    live = SimpleNamespace(state="remediating", resolution_kind=None)
    assert demo.next_state("ctem.mobilize", live)["state"] == "remediating"
    assert demo.next_state("ctem.validation.non_readonly", live)["state"] == "validating"
    scoped = demo.next_state("ctem.scoping.not_relevant", closed)
    assert scoped["state"] == "resolved" and scoped["resolution_kind"] == "not_relevant"
    assert demo.next_state("ctem.scoping.not_relevant", live)["state"] == "analyzing"


def test_a_copy_without_a_source_card_gets_an_approve_or_reject_card() -> None:
    ask = demo.default_ask("ctem.mobilize", "Upgrade Tomcat")
    assert [o["key"] for o in ask["options"]] == ["A", "B"] and ask["recommendation"] == "A"
    assert ask["context"]


# -- PostgreSQL ------------------------------------------------------------------------------------


@asynccontextmanager
async def _database() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    async with scratch_database("ctemdemoreset", tables=ALL_TABLES, extensions=("vector",)) as db:
        yield db.sessions


async def _world(session: AsyncSession) -> dict[str, Any]:
    org = Organization(id=uuid.uuid4(), name="Org", role="primary")
    admin = User(
        id=uuid.uuid4(), email=f"a-{uuid.uuid4().hex[:8]}@test.local", full_name="A", hashed_password="x", role="admin"
    )
    session.add_all([org, admin])
    await session.flush()
    mobilized = CtemCase(
        organization_id=org.id,
        vertical="cyber",
        title="Upgrade Tomcat",
        remediation_kind="upgrade",
        keys=["upgrade:apache/tomcat@9.0.98"],
        pinned_issues=[],
        state="remediating",
        state_since=NOW + timedelta(minutes=3),
        tickets=[{"provider": "jira", "key": "SEC-1", "status": "open"}],
        validations=[{"provider": "openaev", "ref": "sim-1", "result": "failed"}],
    )
    scoped = CtemCase(
        organization_id=org.id,
        vertical="cyber",
        title="Patch OpenSSL",
        remediation_kind="upgrade",
        keys=["upgrade:openssl/openssl@3.0.15"],
        pinned_issues=[],
        state="resolved",
        state_since=NOW + timedelta(minutes=2),
        resolution_kind="not_relevant",
    )
    session.add_all([mobilized, scoped])
    await session.flush()
    session.add_all(
        [
            CtemCaseEvent(case_id=mobilized.id, at=NOW, actor="system", kind="created", to_value="k"),
            CtemCaseEvent(
                case_id=mobilized.id,
                at=NOW + timedelta(minutes=1),
                actor="system",
                kind="gate",
                from_value="ctem.mobilize",
                to_value="waited",
            ),
            CtemCaseEvent(
                case_id=mobilized.id,
                at=NOW + timedelta(minutes=2),
                actor="sam",
                kind="gate",
                from_value="ctem.mobilize",
                to_value="answered",
                evidence="A",
            ),
            CtemCaseEvent(
                case_id=mobilized.id,
                at=NOW + timedelta(minutes=3),
                actor="agent",
                kind="ticket",
                to_value="SEC-1",
            ),
            CtemCaseEvent(case_id=scoped.id, at=NOW, actor="system", kind="created", to_value="k"),
            CtemCaseEvent(
                case_id=scoped.id,
                at=NOW + timedelta(minutes=1),
                actor="system",
                kind="gate",
                from_value="ctem.scoping.not_relevant",
                to_value="waited",
            ),
            CtemCaseEvent(
                case_id=scoped.id,
                at=NOW + timedelta(minutes=2),
                actor="sam",
                kind="state",
                to_value="resolved",
            ),
        ]
    )
    card = WorkItem(
        user_id=admin.id,
        title="Mobilize: Upgrade Tomcat",
        payload={"ctem_case_id": str(mobilized.id), "answer": {"option": "A"}},
        status="done",
        priority="high",
        correlation_key=f"ctem:f1:case-mobilize:{mobilized.id}",
        needs_human=None,
        ask={
            "question": "Mobilize the upgrade of Tomcat?",
            "context": "SEC-1 would be opened.",
            "options": [
                {"key": "A", "label": "Mobilize", "effect": "Open the ticket"},
                {"key": "B", "label": "Reject", "effect": "Back to analysis"},
            ],
            "recommendation": "A",
        },
        source="agent",
    )
    session.add(card)
    await session.commit()
    return {"org": org.id, "admin": admin, "mobilized": mobilized.id, "scoped": scoped.id}


async def _history(session: AsyncSession, case_id: uuid.UUID) -> list[tuple[str, str | None, str | None]]:
    rows = await session.execute(
        select(CtemCaseEvent).where(CtemCaseEvent.case_id == case_id).order_by(CtemCaseEvent.at)
    )
    return [(r.kind, r.from_value, r.to_value) for r in rows.scalars()]


async def _get(session: AsyncSession, case_id: uuid.UUID) -> CtemCase:
    found = await session.get(CtemCase, case_id)
    assert found is not None
    return found


def _replay(card: WorkItem) -> Any:
    return (card.payload or {})[demo.RESET_PAYLOAD_KEY]


async def _card(session: AsyncSession, case_id: uuid.UUID) -> WorkItem:
    row = (
        await session.execute(select(WorkItem).where(WorkItem.correlation_key.like(f"ctem:%{case_id}")))
    ).scalar_one()
    return row


@pytest.mark.integration
async def test_a_copy_reset_to_mobilize_waits_on_its_own_card_and_the_answer_moves_the_copy_alone() -> None:
    async with _database() as sessions, sessions() as session:
        world = await _world(session)
        before = await _history(session, world["mobilized"])
        source = await _get(session, world["mobilized"])
        assert source is not None
        clone = await demo.clone_case(
            session,
            source,
            actor="admin",
            now=NOW + timedelta(hours=1),
            reset_to_gate="mobilize",
            user_id=world["admin"].id,
        )
        clone_id = clone.id
        await session.commit()
        session.expire_all()
        copy = await _get(session, clone_id)
        assert copy is not None and copy.demo is True
        assert copy.state == "waiting_decision" and copy.tickets == []
        history = await _history(session, clone_id)
        # The source's history up to its wait on mobilize, then the gate pending again; no note (#3528).
        assert history == [before[0], ("gate", "ctem.mobilize", "waited")]
        card = await _card(session, clone_id)
        assert card.correlation_key == f"ctem:f1:case-mobilize:{clone_id}"
        assert card.status == "blocked" and card.needs_human is True
        assert (card.ask or {})["question"] == "Mobilize the upgrade of Tomcat?"
        assert "answer" not in (card.payload or {})
        replay = _replay(card)
        found = await demo.demo_case_of_key(session, card.correlation_key)
        assert found is not None and found.id == clone_id
        demo.record_demo_answer(
            session,
            found,
            correlation_key=str(card.correlation_key),
            said="[A] Mobilize",
            by="sam",
            now=NOW + timedelta(hours=2),
            replay=replay,
            label="Mobilize",
        )
        await session.commit()
        session.expire_all()
        assert (await _get(session, clone_id)).state == "remediating"
        # The source is untouched: same state, same history, its card not reopened.
        source = await _get(session, world["mobilized"])
        assert source.state == "remediating" and source.tickets and await _history(session, source.id) == before
        source_card = await _card(session, world["mobilized"])
        assert source_card.status == "done"
        # Hidden from the list unless asked.
        listed = {c.id for c, _ in await store.list_cases(session, organization_id=world["org"], vertical="cyber")}
        assert clone_id not in listed


@pytest.mark.integration
async def test_a_rejected_mobilize_card_sends_the_copy_back_to_analysis() -> None:
    async with _database() as sessions, sessions() as session:
        world = await _world(session)
        source = await _get(session, world["mobilized"])
        clone = await demo.clone_case(
            session,
            source,
            actor="admin",
            now=NOW + timedelta(hours=1),
            reset_to_gate="mobilize",
            user_id=world["admin"].id,
        )
        await session.commit()
        card = await _card(session, clone.id)
        demo.record_demo_answer(
            session,
            clone,
            correlation_key=str(card.correlation_key),
            said="[B] Reject",
            by="sam",
            now=NOW + timedelta(hours=2),
            replay=_replay(card),
            label="Reject",
        )
        await session.commit()
        assert clone.state == "analyzing"


@pytest.mark.integration
async def test_a_copy_reset_to_scoping_of_a_case_closed_not_relevant_waits_on_the_scoping_card() -> None:
    async with _database() as sessions, sessions() as session:
        world = await _world(session)
        source = await _get(session, world["scoped"])
        clone = await demo.clone_case(
            session,
            source,
            actor="admin",
            now=NOW + timedelta(hours=1),
            reset_to_gate="scoping",
            user_id=world["admin"].id,
        )
        clone_id = clone.id
        await session.commit()
        session.expire_all()
        copy = await _get(session, clone_id)
        assert copy.state == "waiting_decision" and copy.resolution_kind is None
        history = await _history(session, clone_id)
        assert ("state", None, "resolved") not in history
        assert history[-1] == ("gate", "ctem.scoping.not_relevant", "waited")
        card = await _card(session, clone_id)
        assert card.correlation_key == f"ctem:scoping-not-relevant:{clone_id}" and card.needs_human is True
        assert [o["key"] for o in (card.ask or {})["options"]] == ["A", "B"]
        demo.record_demo_answer(
            session,
            copy,
            correlation_key=str(card.correlation_key),
            said="[A] Approve",
            by="sam",
            now=NOW + timedelta(hours=2),
            replay=_replay(card),
            label="Approve",
        )
        await session.commit()
        session.expire_all()
        copy = await _get(session, clone_id)
        assert copy.state == "resolved" and copy.resolution_kind == "not_relevant"
        source = await _get(session, world["scoped"])
        assert source.state == "resolved" and source.resolution_kind == "not_relevant"


@pytest.mark.integration
async def test_a_copy_of_a_card_flagged_stale_on_retarget_starts_unflagged() -> None:
    from app.services.ctem_decision_retarget import (FILED_FOR_KEY,
                                                     RETARGETED_TO_KEY,
                                                     STALE_KEY,
                                                     decision_version,
                                                     stale_retarget)

    async with _database() as sessions, sessions() as session:
        world = await _world(session)
        source_card = await _card(session, world["mobilized"])
        source_card.payload = {
            **(source_card.payload or {}),
            FILED_FOR_KEY: "9.0.98",
            STALE_KEY: True,
            RETARGETED_TO_KEY: "9.0.99",
        }
        (await _get(session, world["mobilized"])).fixed_version = "9.0.99"
        await session.commit()
        source = await _get(session, world["mobilized"])
        clone = await demo.clone_case(
            session,
            source,
            actor="admin",
            now=NOW + timedelta(hours=1),
            reset_to_gate="mobilize",
            user_id=world["admin"].id,
        )
        clone_id = clone.id
        await session.commit()
        session.expire_all()
        card = await _card(session, clone_id)
        payload = card.payload or {}
        assert not {STALE_KEY, RETARGETED_TO_KEY} & set(payload)
        # Stamped with the copy's own version, as the creation hook does for a CTEM card (#3484).
        assert payload[FILED_FOR_KEY] == "9.0.99"
        assert decision_version(payload, "9.0.99") == {FILED_FOR_KEY: "9.0.99", "stale": False}
        # The answer reaches the demo replay: the card is not read as a stale decision.
        assert await stale_retarget(session, card) is None
        # The source's card keeps its flag.
        assert (await _card(session, world["mobilized"])).payload[STALE_KEY] is True


@pytest.mark.integration
async def test_a_copy_reset_before_a_validation_launch_approval_drops_the_results() -> None:
    async with _database() as sessions, sessions() as session:
        world = await _world(session)
        source = await _get(session, world["mobilized"])
        clone = await demo.clone_case(
            session,
            source,
            actor="admin",
            now=NOW + timedelta(hours=1),
            reset_to_gate="validation",
            user_id=world["admin"].id,
        )
        clone_id = clone.id
        await session.commit()
        session.expire_all()
        copy = await _get(session, clone_id)
        assert copy.state == "waiting_decision" and copy.validations == [] and copy.tickets == []
        assert (await _history(session, clone_id))[-1] == ("gate", "ctem.validation.non_readonly", "waited")
        card = await _card(session, clone_id)
        assert card.correlation_key == f"ctem:validation:{clone_id}"
        assert _replay(card)["state"] == "validating"
        source = await _get(session, world["mobilized"])
        assert source.validations and source.tickets
