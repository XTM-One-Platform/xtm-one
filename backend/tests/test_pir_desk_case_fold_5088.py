"""The PIR desk case fold names its cases from the entity and never keys one on a container (#5088).

The #5074 fold recorded its hunt signal with no ``subject_label``, so the case it opened was titled
``Respond to <raw OpenCTI id>``; a follow-up card's subject was taken as a threat with no type check,
so a card on a Report opened a case keyed on the report; and a card with no person stayed unresolved
at every boot, so the version marker was never written. The fold now reads the entity (type, name,
the threats a container holds) with the card's person's access, else the organization's; repairs in
place the cases it opened before; and lists the PIR desk cards of a case among its pending decisions.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import select

import app.models  # noqa: F401 - registers every mapper on Base.metadata
from app.models import decision_hooks
from app.models.ctem_case import CtemCase
from app.models.ctem_signal import CtemSignal
from app.models.organization import Organization
from app.models.user import User
from app.models.work_item import WorkItem
from app.services import pir_desk_case_fold as pir
from tests.scratch_database import ALL_TABLES, scratch_database
from tests.work_item_owner import add_owner

NOW = datetime(2026, 12, 12, 1, 0, tzinfo=UTC)
THREAT = "a1b2c3d4-e5f6-4071-8a9b-0c1d2e3f4a5b"
REPORT = "4e9f0a11-7777-4777-8777-aaaaaaaaaaaa"
EMPTY_REPORT = "5f0a1b22-8888-4888-8888-bbbbbbbbbbbb"

ENTITIES = {
    THREAT: pir.Entity(oid=THREAT, entity_type="intrusion-set", name="APT-Y"),
    REPORT: pir.Entity(
        oid=REPORT,
        entity_type="report",
        name="Q4 report",
        container=True,
        threats=((THREAT, "intrusion-set", "APT-Y"),),
    ),
    EMPTY_REPORT: pir.Entity(oid=EMPTY_REPORT, entity_type="report", name="Empty report", container=True),
}


async def _lookup(db: Any, reader: uuid.UUID, oid: str) -> pir.Entity:
    return ENTITIES.get(oid, pir.Entity(oid=oid, missing=True))


# -- pure ------------------------------------------------------------------------------------------


def test_entity_of_reads_type_name_and_the_threats_a_container_holds() -> None:
    data = {
        "stixCoreObject": {
            "id": REPORT,
            "entity_type": "Report",
            "representative": {"main": "Q4 report"},
            "objects": {
                "edges": [
                    {"node": {"id": THREAT, "entity_type": "Intrusion-Set", "representative": {"main": "APT-Y"}}},
                    {"node": {"id": "ind-1", "entity_type": "Indicator", "representative": {"main": "1.2.3.4"}}},
                    {"node": {"id": THREAT, "entity_type": "Intrusion-Set"}},
                ]
            },
        }
    }
    entity = pir.entity_of(REPORT, data)
    assert entity.entity_type == "report" and entity.name == "Q4 report" and entity.container
    assert entity.threats == ((THREAT, "intrusion-set", "APT-Y"),) and not entity.is_threat
    assert pir.entity_of(THREAT, {"stixCoreObject": None}).missing


def test_container_and_threat_types() -> None:
    assert pir.is_threat_type("Intrusion-Set") and pir.is_threat_type("malware")
    assert not pir.is_threat_type("report")
    assert pir.is_container_type("Report") and pir.is_container_type("case-incident")
    assert pir.is_container_type("grouping") and not pir.is_container_type("intrusion-set")


async def test_a_followup_card_on_a_report_is_about_the_threats_it_holds() -> None:
    item = SimpleNamespace(waits_for_user_id=uuid.uuid4(), user_id=None)
    got = await pir.read_card_entities(None, item, pir.Card("followup", REPORT), lookup=_lookup)
    assert got.threats == ((THREAT, "intrusion-set"),) and got.name_of(THREAT) == "APT-Y"


async def test_a_followup_card_on_a_report_with_no_threat_is_gone() -> None:
    item = SimpleNamespace(waits_for_user_id=uuid.uuid4(), user_id=None)
    got = await pir.read_card_entities(None, item, pir.Card("followup", EMPTY_REPORT), lookup=_lookup)
    assert not got.threats and "holds no threat" in got.gone


async def test_the_case_lists_the_pir_desk_cards_linked_to_it(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services import ctem_gate_order as order
    from app.services import work_item as work_item_service

    case_id = str(uuid.uuid4())

    async def _list(**kwargs: Any) -> list[dict[str, Any]]:
        if kwargs.get("correlation_key_prefix") != order.PIR_DESK_PREFIX:
            return []
        return [
            {
                "id": "card",
                "correlation_key": f"opencti:pir-desk:followup:{THREAT}",
                "title": "Follow up APT-Y",
                "needs_human": True,
                "payload": {"ctem_case_id": case_id},
                "created_at": "2026-12-12T00:00:00",
            },
            {
                "id": "other",
                "correlation_key": f"opencti:pir-desk:followup:{REPORT}",
                "title": "Another case",
                "needs_human": True,
                "payload": {"ctem_case_id": str(uuid.uuid4())},
            },
            {"id": "worked", "correlation_key": "opencti:pir-desk:x", "needs_human": False, "payload": {}},
        ]

    monkeypatch.setattr(work_item_service, "list_work_items", _list)
    pending = await order.pending_decisions(case_id, user_id="u1")
    assert [(p["work_item_id"], p["key"]) for p in pending] == [("card", f"opencti:pir-desk:followup:{THREAT}")]


# -- PostgreSQL ------------------------------------------------------------------------------------


@asynccontextmanager
async def _database() -> AsyncIterator[Any]:
    decision_hooks._HAS_TABLE.clear()
    async with scratch_database("pirfold5088", tables=ALL_TABLES, extensions=("vector",)) as db:
        yield db.sessions


async def _people(sessions: Any) -> dict[str, Any]:
    org = Organization(id=uuid.uuid4(), name="Org", role="primary")
    user = User(id=uuid.uuid4(), email=f"p-{uuid.uuid4().hex[:8]}@test.local", full_name="P", hashed_password="x")
    async with sessions() as session:
        session.add_all([org, user])
        await session.commit()
    await add_owner(sessions, user.id)
    return {"org": org.id, "user": user}


async def _card(sessions: Any, world: dict[str, Any], key: str, *, person: bool = True) -> uuid.UUID:
    async with sessions() as session:
        card = WorkItem(
            id=uuid.uuid4(),
            user_id=world["user"].id if person else None,
            title="PIR desk card",
            description="Follow up.",
            payload={},
            status="blocked",
            priority="high",
            correlation_key=key,
            needs_human=True,
            waits_for_user_id=world["user"].id if person else None,
            ask={"question": "Decide?", "options": [{"key": "A", "label": "Yes"}, {"key": "B", "label": "No"}]},
            source="agent",
            last_activity_at=NOW,
        )
        session.add(card)
        await session.commit()
        return card.id


def _followups(**_: Any) -> pir.EntityReader:
    """The production reader with the test lookup (no OpenCTI in a test)."""

    async def read(db: Any, item: Any, card: pir.Card) -> pir.EntityRead:
        return await pir.read_card_entities(db, item, card, lookup=_lookup)

    return read


async def _repair(sessions: Any) -> dict[str, Any]:
    async with sessions() as session:
        counts = await pir.fold_pir_desk_cards(session, now=NOW, read=_followups(), lookup=_lookup)
        await session.commit()
        return counts


async def _cases(sessions: Any) -> list[CtemCase]:
    async with sessions() as session:
        return list((await session.execute(select(CtemCase))).scalars().all())


@pytest.mark.integration
async def test_a_followup_on_an_intrusion_set_opens_a_case_named_after_it() -> None:
    async with _database() as sessions:
        world = await _people(sessions)
        await _card(sessions, world, f"opencti:pir-desk:followup:{THREAT}")
        counts = await _repair(sessions)
        assert counts["opened"] == 1 and counts["unresolved"] == 0, counts
        (case,) = await _cases(sessions)
        assert case.title == "Respond to APT-Y"
        async with sessions() as session:
            signal = (await session.execute(select(CtemSignal))).scalars().one()
            assert signal.subject_label == "APT-Y" and "label_unread" not in signal.evidence


@pytest.mark.integration
async def test_a_followup_on_a_report_joins_the_threat_case_never_a_report_case() -> None:
    async with _database() as sessions:
        world = await _people(sessions)
        card = await _card(sessions, world, f"opencti:pir-desk:followup:{REPORT}")
        counts = await _repair(sessions)
        assert counts["opened"] == 1 and counts["unresolved"] == 0, counts
        (case,) = await _cases(sessions)
        assert f"manual:threat/opencti:{THREAT}" in case.keys
        assert not any(REPORT in str(k) for k in case.keys) and case.title == "Respond to APT-Y"
        async with sessions() as session:
            item = await session.get(WorkItem, card)
            assert item is not None and item.payload["ctem_case_id"] == str(case.id)


@pytest.mark.integration
async def test_a_followup_on_a_report_with_no_threat_is_unresolvable_and_opens_nothing() -> None:
    async with _database() as sessions:
        world = await _people(sessions)
        card = await _card(sessions, world, f"opencti:pir-desk:followup:{EMPTY_REPORT}")
        counts = await _repair(sessions)
        assert counts["unresolvable"] == 1 and counts["unresolved"] == 0 and counts["opened"] == 0, counts
        assert await _cases(sessions) == []
        async with sessions() as session:
            item = await session.get(WorkItem, card)
            assert item is not None and "holds no threat" in item.payload[pir.UNRESOLVABLE_KEY]["reason"]


@pytest.mark.integration
async def test_cards_with_no_person_and_no_organization_access_let_the_pass_complete() -> None:
    async with _database() as sessions:
        world = await _people(sessions)
        await _card(sessions, world, f"opencti:pir-desk:followup:{THREAT}", person=False)
        counts = await _repair(sessions)
        assert counts["unresolved"] == 0 and counts["unresolvable"] == 1, counts


async def _fold_case(sessions: Any, world: dict[str, Any], subject: str, card_key: str) -> uuid.UUID:
    """A case the #5074 fold opened: titled and keyed with the raw OpenCTI id, its signal unnamed."""
    async with sessions() as session:
        case = CtemCase(
            organization_id=world["org"],
            vertical="cyber",
            title=f"Respond to {subject}",
            remediation_kind="manual",
            keys=[f"manual:threat/opencti:{subject}"],
            pinned_issues=[],
            state="new",
            state_since=NOW,
        )
        session.add(case)
        await session.flush()
        session.add(
            CtemSignal(
                organization_id=world["org"],
                trigger_path="relevant_threat",
                lens="world",
                source_provider="opencti",
                source_external_id=subject,
                subject_kind="threat",
                subject_ref=subject,
                evidence={"pir_desk_card": card_key, "entity": subject, "recorded_by": "pir-desk-case-fold 5074.1"},
                dedupe_key=f"pir-desk:hunt:{subject}",
                state="case_opened",
                case_id=case.id,
                recorded_via="listener",
                recorded_by="system",
            )
        )
        await session.commit()
        return case.id


@pytest.mark.integration
async def test_the_backfill_renames_a_raw_id_case_in_place_once() -> None:
    async with _database() as sessions:
        world = await _people(sessions)
        key = f"opencti:pir-desk:followup:{THREAT}"
        case_id = await _fold_case(sessions, world, THREAT, key)
        await _card(sessions, world, key)
        first = await _repair(sessions)
        assert first["renamed"] == 1 and first["unresolved"] == 0, first
        (case,) = await _cases(sessions)
        assert case.id == case_id and case.title == "Respond to APT-Y"
        again = await _repair(sessions)
        assert again["renamed"] == again["merged"] == 0
        (same,) = await _cases(sessions)
        assert same.title == "Respond to APT-Y"


@pytest.mark.integration
async def test_the_backfill_merges_a_report_keyed_case_into_the_threat_case_with_its_card() -> None:
    async with _database() as sessions:
        world = await _people(sessions)
        key = f"opencti:pir-desk:followup:{REPORT}"
        report_case = await _fold_case(sessions, world, REPORT, key)
        card = await _card(sessions, world, key)
        async with sessions() as session:
            item = await session.get(WorkItem, card)
            item.payload = {"ctem_case_id": str(report_case)}
            await session.commit()
        counts = await _repair(sessions)
        assert counts["merged"] == 1, counts
        cases = await _cases(sessions)
        assert [c.id for c in cases if c.id == report_case] == []
        survivor = next(c for c in cases if f"manual:threat/opencti:{THREAT}" in c.keys)
        assert not any(REPORT in str(k) for k in survivor.keys)
        async with sessions() as session:
            item = await session.get(WorkItem, card)
            assert item is not None and item.payload["ctem_case_id"] == str(survivor.id)
        again = await _repair(sessions)
        assert again["merged"] == 0 and len(await _cases(sessions)) == len(cases)
