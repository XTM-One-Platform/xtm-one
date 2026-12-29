"""#5875: a PIR hunt lives in its hunting case; the rolling filing draft is a decision outside any case.

Pure tests on the card scope rule (A, C, E), the desk prompts (A, C) and the fold (D); the PostgreSQL
tests (``integration`` marker) cover the stall sweep (acceptance 1 and 7) and a Loop decision with no
case link (acceptance 6).
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any

import pytest
from sqlalchemy import String, cast, select

import app.models  # noqa: F401 - registers every mapper on Base.metadata
from app.agents import opencti_pir_desk as desk
from app.models import decision_hooks
from app.models.ctem_case import CtemCase
from app.models.organization import Organization
from app.models.user import User
from app.models.work_item import WorkItem
from app.services import pir_desk_case_fold as pir
from app.services import work_item as work_item_service
from app.services.ctem.cases import case_stall as stall
from app.services.ctem.cases import open_gates
from app.services.ctem.decisions import gate_order as order
from tests.scratch_database import ALL_TABLES, scratch_database
from tests.work_item_owner import add_owner

NOW = datetime(2026, 12, 16, 9, 0, tzinfo=UTC)
CASE_T = "11111111-1111-4111-8111-111111111111"
CASE_A = "22222222-2222-4222-8222-222222222222"
THREAT_T = "a1b2c3d4-e5f6-4071-8a9b-0c1d2e3f4a5b"
THREAT_U = "b1b2c3d4-e5f6-4071-8a9b-0c1d2e3f4a5c"
DRAFT_KEY = "opencti:pir-desk:approval:draft:d7a1b2c3-1111-4000-8000-cccccccccccc"


# -- the scope rule (A, C, E) ----------------------------------------------------------------------


def test_a_hunt_card_is_a_decision_of_its_case() -> None:
    payload = {"draft_scope": "hunt", "threat_id": THREAT_T, "ctem_case_id": CASE_T}
    assert order.pir_card_scope(payload, DRAFT_KEY) == open_gates.PIR_HUNT_SCOPE


def test_a_filing_card_is_outside_cases_even_with_a_case_link() -> None:
    payload = {"draft_scope": "filing", "ctem_case_ids": [CASE_A], "related_case_ids": [CASE_A]}
    assert order.pir_card_scope(payload, DRAFT_KEY) == open_gates.PIR_FILING_SCOPE


def test_a_legacy_draft_card_with_one_threat_and_its_one_case_stays_hunt() -> None:
    """E: the draft stages exactly one threat and the card names exactly that case."""
    assert order.pir_card_scope({"threat_id": THREAT_T, "ctem_case_id": CASE_T}, DRAFT_KEY) == "hunt"
    assert order.pir_card_scope({"threat_ids": [THREAT_T], "ctem_case_ids": [CASE_T]}, DRAFT_KEY) == "hunt"


def test_a_legacy_draft_card_serving_several_cases_or_threats_reads_as_filing() -> None:
    """E: the rolling draft of before #5875, mixing threats and filings, borrows no case's SLA."""
    many_cases = {"threat_id": THREAT_T, "ctem_case_ids": [CASE_T, CASE_A]}
    many_threats = {"threat_ids": [THREAT_T, THREAT_U], "ctem_case_id": CASE_T}
    no_threat = {"ctem_case_ids": [CASE_T]}
    for payload in (many_cases, many_threats, no_threat, {}, None):
        assert order.pir_card_scope(payload, DRAFT_KEY) == open_gates.PIR_FILING_SCOPE


def test_a_legacy_hits_or_followup_card_is_about_one_threat() -> None:
    assert order.pir_card_scope({"ctem_case_id": CASE_T}, "opencti:pir-desk:followup:hits:rule-1") == "hunt"
    assert order.pir_card_scope({}, f"opencti:pir-desk:followup:{THREAT_T}") == "hunt"
    assert order.pir_card_scope({}, "opencti:pir-desk:lost-case:pir-1") == "filing"


def test_the_waiting_reader_counts_hunt_cards_and_never_filing_cards() -> None:
    """F with the shared reader of #5834: ``decisions_wait`` counts a hunt card, never a filing card."""
    hunt = {"family": "pir_desk", "waiting": True, "scope": "hunt", "asked_at": "2026-12-16T09:00:00+00:00"}
    filing = {"family": "pir_desk", "waiting": True, "scope": "filing", "asked_at": "2026-12-16T08:00:00+00:00"}
    waited = order.decisions_wait(None, [hunt, filing], owner="owner-1")
    assert waited == {"gate": None, "by": "owner-1", "since": hunt["asked_at"], "decisions": 1}
    assert order.decisions_wait(None, [filing], owner="owner-1") is None


async def test_pending_decisions_keeps_hunt_cards_and_drops_filing_cards(monkeypatch: pytest.MonkeyPatch) -> None:
    """F: the real ``pending_decisions`` reads ``pir_card_scope`` on each PIR desk card of the case."""

    async def no_cards(*_args: Any, **_kwargs: Any) -> list[dict[str, Any]]:
        return []

    async def pir_cards(*_args: Any, **_kwargs: Any) -> list[dict[str, Any]]:
        return [
            {"work_item_id": "hunt", "scope": open_gates.PIR_HUNT_SCOPE, "_at": "1"},
            {"work_item_id": "filing", "scope": open_gates.PIR_FILING_SCOPE, "_at": "2"},
        ]

    monkeypatch.setattr(order, "_open_execution_faults", no_cards)
    monkeypatch.setattr(order, "_open_pir_desk_cards", pir_cards)
    monkeypatch.setattr(order, "_open_detection_gap_cards", no_cards)
    monkeypatch.setattr(order, "_open_rule_change_cards", no_cards)
    monkeypatch.setattr(work_item_service, "list_work_items", no_cards)
    found = await order.pending_decisions(CASE_T, user_id="u")
    assert [d.get("work_item_id") for d in found] == ["hunt"]


# -- the desk prompts (A, C) -----------------------------------------------------------------------


def test_a_hunt_package_gets_a_draft_of_its_own() -> None:
    flat = desk._ONE_PACKAGE.replace("\n", " ")
    assert "A hunt package lives in a draft of its own, one per hunted threat" in flat
    assert "never stage a hunt package or its detections in the PIR's rolling draft" in flat


def test_the_hunt_card_names_its_case_its_threat_and_its_scope() -> None:
    flat = (desk._NO_CASE_NO_CARD + desk._DRAFT_APPROVAL).replace("\n", " ")
    assert "naming that case as ctem_case_id, with draft_scope hunt and the threat's OpenCTI id as threat_id" in flat
    assert "the open case tracking the threat or its CVE first, never a second case" in flat


def test_the_rolling_draft_card_is_outside_cases_with_related_cases() -> None:
    flat = (desk._DRAFT_APPROVAL + desk._ROLLING_DRAFT).replace("\n", " ")
    assert "The rolling draft's card carries draft_scope filing and no ctem_case_id or ctem_case_ids" in flat
    assert "related_case_ids" in flat and "recomputed at every refresh" in flat
    assert "never a hunt package (#5875)" in flat


# -- the fold (D) ----------------------------------------------------------------------------------


def test_the_fold_opens_no_subject_case_any_more() -> None:
    assert not hasattr(pir, "open_subject_case") and not hasattr(pir, "SUBJECT_CASE_KEY")
    assert "outside_cases" in pir.COUNT_KEYS


# -- PostgreSQL: stall sweep and decisions outside cases (acceptance 1, 6, 7) ----------------------


@asynccontextmanager
async def _database() -> AsyncIterator[Any]:
    decision_hooks._HAS_TABLE.clear()
    async with scratch_database("pirhunt5875", tables=ALL_TABLES, extensions=("vector",)) as db:
        yield db.sessions


async def _world(sessions: Any) -> dict[str, Any]:
    org = Organization(id=uuid.uuid4(), name="Org", role="primary")
    user = User(id=uuid.uuid4(), email=f"p-{uuid.uuid4().hex[:8]}@test.local", full_name="P", hashed_password="x")
    async with sessions() as session:
        session.add_all([org, user])
        await session.commit()
    await add_owner(sessions, user.id)
    return {"org": org.id, "user": user}


async def _case(sessions: Any, world: dict[str, Any]) -> uuid.UUID:
    async with sessions() as session:
        case = CtemCase(
            organization_id=world["org"],
            vertical="cyber",
            title="Respond to T",
            remediation_kind="manual",
            keys=[f"manual:threat/opencti:{THREAT_T}"],
            pinned_issues=[],
            state="new",
            state_since=NOW,
        )
        session.add(case)
        await session.commit()
        return case.id


async def _card(sessions: Any, world: dict[str, Any], key: str, payload: dict[str, Any]) -> uuid.UUID:
    async with sessions() as session:
        card = WorkItem(
            id=uuid.uuid4(),
            user_id=world["user"].id,
            title="Validate the draft",
            description="Decide.",
            payload=payload,
            status="blocked",
            priority="high",
            correlation_key=key,
            needs_human=True,
            waits_for_user_id=world["user"].id,
            ask={"question": "Validate?", "options": [{"key": "A", "label": "Yes"}, {"key": "B", "label": "No"}]},
            source="agent",
            last_activity_at=NOW,
        )
        session.add(card)
        await session.commit()
        return card.id


async def _waits(sessions: Any, case_id: uuid.UUID) -> bool:
    async with sessions() as session:
        query = select(CtemCase.id).where(CtemCase.id == case_id, stall._waits_on_someone(cast(CtemCase.id, String)))
        return (await session.execute(query)).scalar_one_or_none() is not None


@pytest.mark.integration
async def test_a_hunt_card_makes_its_case_wait_on_a_person() -> None:
    """Acceptance 1: the hunt draft card drives the case's wait."""
    async with _database() as sessions:
        world = await _world(sessions)
        case_id = await _case(sessions, world)
        payload = {"draft_scope": "hunt", "threat_id": THREAT_T, "ctem_case_id": str(case_id)}
        await _card(sessions, world, DRAFT_KEY, payload)
        assert await _waits(sessions, case_id)


@pytest.mark.integration
async def test_a_legacy_followup_card_makes_its_case_wait_on_a_person() -> None:
    """E in the sweep: a hits or follow-up card with no ``draft_scope`` is a hunt card, as ``pir_card_scope`` reads it."""
    async with _database() as sessions:
        world = await _world(sessions)
        case_id = await _case(sessions, world)
        await _card(sessions, world, "opencti:pir-desk:followup:hits:rule-1", {"ctem_case_id": str(case_id)})
        assert await _waits(sessions, case_id)


@pytest.mark.integration
async def test_a_legacy_single_threat_draft_card_makes_its_case_wait_and_a_mixed_one_does_not() -> None:
    """E in the sweep: one threat and one case is hunt; several cases or threats is filing."""
    async with _database() as sessions:
        world = await _world(sessions)
        case_id = await _case(sessions, world)
        mixed = {"threat_ids": [THREAT_T, THREAT_U], "ctem_case_ids": [str(case_id)]}
        await _card(sessions, world, DRAFT_KEY, mixed)
        assert not await _waits(sessions, case_id)
        single = {"threat_ids": [THREAT_T], "ctem_case_ids": [str(case_id)]}
        await _card(sessions, world, f"{DRAFT_KEY}-2", single)
        assert await _waits(sessions, case_id)


@pytest.mark.integration
async def test_a_case_whose_only_card_is_a_filing_card_waits_on_nothing() -> None:
    """Acceptance 7 (negative): the stall sweep sees the case."""
    async with _database() as sessions:
        world = await _world(sessions)
        case_id = await _case(sessions, world)
        payload = {"draft_scope": "filing", "ctem_case_id": str(case_id), "related_case_ids": [str(case_id)]}
        await _card(sessions, world, DRAFT_KEY, payload)
        assert not await _waits(sessions, case_id)


@pytest.mark.integration
async def test_a_decision_with_no_case_link_is_kept_and_waits_for_its_person() -> None:
    """Acceptance 6: no write refuses it, no case is forced on it, the fold leaves it as it is."""
    async with _database() as sessions:
        world = await _world(sessions)
        card_id = await _card(sessions, world, "ctem-loop:setting:review-cadence", {})
        assert await order.case_reference_warnings(None, "ctem-loop:setting:review-cadence", None, None) == []
        assert order.waiting_state_refusal(CASE_T, set()) is not None  # binds a case's own move only
        async with sessions() as session:
            counts = await pir.fold_pir_desk_cards(session, now=NOW)
            await session.commit()
        assert counts["opened"] == 0
        async with sessions() as session:
            card = await session.get(WorkItem, card_id)
            assert card is not None and card.needs_human and card.status == "blocked"
            assert (await session.execute(select(CtemCase))).scalars().all() == []
