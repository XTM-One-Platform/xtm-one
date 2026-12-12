"""PIR desk cards filed before the desk recorded hunt signals land in their CTEM case at boot (#5074).

The #4968 fold found a card's case only through a desk signal naming the card's draft or rule, so
the cards filed before slice 1 (and the draft cards whose threat case another source opened) stayed
``unresolved`` on every boot and the marker was never written. The fold now resolves such a card
through the OpenCTI entities it is about: the ids it names, else the threats its draft stages or its
rule indicates; a card whose entities cannot exist any more is recorded ``unresolvable``, terminal.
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
from app.models.work_item import WORK_ITEM_OPEN_STATUSES, WorkItem
from app.services import pir_desk_case_fold as pir
from app.services import work_item_case_decision_fold as fold
from tests.scratch_database import ALL_TABLES, scratch_database
from tests.work_item_owner import add_owner

NOW = datetime(2026, 12, 11, 21, 0, tzinfo=UTC)
THREAT = "a1b2c3d4-e5f6-4071-8a9b-0c1d2e3f4a5b"
DRAFT = "d7a1b2c3-1111-4000-8000-cccccccccccc"
RULE = "c0ffee00-2222-4222-8333-dddddddddddd"


# -- pure ------------------------------------------------------------------------------------------


def test_ids_in_card_reads_payload_ask_and_text_but_never_the_key_subject() -> None:
    card = pir.Card("draft", DRAFT)
    item = SimpleNamespace(
        id=uuid.uuid4(),
        payload={"draft": DRAFT, "entity": THREAT.upper()},
        ask={"question": f"Validate draft {DRAFT}?"},
        title="Validate the hunt package",
        description=f"Threat {THREAT} and draft {DRAFT}.",
    )
    assert pir.ids_in_card(item, card) == [THREAT]
    bare = SimpleNamespace(id=uuid.uuid4(), payload={}, ask=None, title="t", description=f"draft {DRAFT}")
    assert pir.ids_in_card(bare, card) == []


def test_threats_of_keeps_threat_objects_once() -> None:
    nodes = [
        {"id": THREAT, "entity_type": "Intrusion-Set"},
        {"id": THREAT, "entity_type": "Intrusion-Set"},
        {"id": "b" * 8 + "-0000-4000-8000-" + "e" * 12, "entity_type": "Indicator"},
        {"id": "c" * 8 + "-0000-4000-8000-" + "f" * 12, "entity_type": "Malware"},
        None,
        {"entity_type": "Campaign"},
    ]
    assert pir.threats_of(nodes) == (
        (THREAT, "intrusion-set"),
        ("c" * 8 + "-0000-4000-8000-" + "f" * 12, "malware"),
    )


def test_unresolvable_is_counted_in_the_report() -> None:
    assert "unresolvable" in pir.COUNT_KEYS
    assert pir.COUNT_KEYS.index("unresolvable") < pir.COUNT_KEYS.index("unresolved")


async def test_a_followup_card_on_a_threat_is_about_that_threat_and_its_name() -> None:
    """#5088: the follow-up's subject is read for its type and name with the card's person's access."""
    person = uuid.uuid4()
    seen: list[tuple[Any, str]] = []

    async def lookup(db: Any, reader: uuid.UUID, oid: str) -> pir.Entity:
        seen.append((reader, oid))
        return pir.Entity(oid=oid, entity_type="intrusion-set", name="APT-Y")

    item = SimpleNamespace(waits_for_user_id=person, user_id=None)
    got = await pir.read_card_entities(None, item, pir.Card("followup", THREAT), lookup=lookup)
    assert got.threats == ((THREAT, "intrusion-set"),) and got.name_of(THREAT) == "APT-Y"
    assert not got.gone and not got.error and seen == [(person, THREAT)]


# -- PostgreSQL ------------------------------------------------------------------------------------


@asynccontextmanager
async def _database() -> AsyncIterator[Any]:
    decision_hooks._HAS_TABLE.clear()
    async with scratch_database("pirfold5074", tables=ALL_TABLES, extensions=("vector",)) as db:
        yield db.sessions


def _reader(**answers: pir.EntityRead) -> pir.EntityReader:
    """A reader answering per card kind, counting its calls (no OpenCTI in a test)."""
    calls: list[str] = []

    async def read(db: Any, item: Any, card: pir.Card) -> pir.EntityRead:
        calls.append(card.kind)
        return answers.get(card.kind, pir.EntityRead(error="not read"))

    read.calls = calls  # type: ignore[attr-defined]
    return read


async def _people(sessions: Any) -> dict[str, Any]:
    org = Organization(id=uuid.uuid4(), name="Org", role="primary")
    user = User(id=uuid.uuid4(), email=f"p-{uuid.uuid4().hex[:8]}@test.local", full_name="P", hashed_password="x")
    async with sessions() as session:
        session.add_all([org, user])
        await session.commit()
    await add_owner(sessions, user.id)
    return {"org": org.id, "user": user}


async def _listener_case(sessions: Any, world: dict[str, Any], *, state: str, resolution: str | None) -> uuid.UUID:
    """The threat's case opened by the OpenCTI threat listener: its signal names no draft and no rule."""
    async with sessions() as session:
        case = CtemCase(
            organization_id=world["org"],
            vertical="cyber",
            title="Respond to APT-Y",
            remediation_kind="manual",
            keys=[f"manual:threat/opencti:{THREAT}"],
            pinned_issues=[],
            state=state,
            state_since=NOW,
            resolution_kind=resolution,
        )
        session.add(case)
        await session.flush()
        session.add(
            CtemSignal(
                organization_id=world["org"],
                trigger_path="relevant_threat",
                lens="world",
                source_provider="opencti",
                source_external_id=THREAT,
                subject_kind="threat",
                subject_ref=THREAT,
                evidence={"stix_type": "intrusion-set"},
                dedupe_key=f"relevant_threat:opencti:{THREAT}",
                state="case_opened",
                case_id=case.id,
                recorded_via="listener",
                recorded_by="system",
            )
        )
        await session.commit()
        return case.id


async def _card(sessions: Any, world: dict[str, Any], key: str, description: str = "Validate it.") -> uuid.UUID:
    async with sessions() as session:
        card = WorkItem(
            id=uuid.uuid4(),
            user_id=world["user"].id,
            title="PIR desk card",
            description=description,
            payload={},
            status="blocked",
            priority="high",
            correlation_key=key,
            needs_human=True,
            waits_for_user_id=world["user"].id,
            ask={"question": "Decide?", "options": [{"key": "A", "label": "Yes"}, {"key": "B", "label": "No"}]},
            source="agent",
            last_activity_at=NOW,
        )
        session.add(card)
        await session.commit()
        return card.id


async def _named_threat(db: Any, reader: uuid.UUID, oid: str) -> pir.Entity:
    """The #5088 backfill's read: every fold case's subject is the threat APT-Y (no OpenCTI in a test)."""
    return pir.Entity(oid=oid, entity_type="intrusion-set", name="APT-Y")


async def _repair(sessions: Any, read: pir.EntityReader) -> dict[str, Any]:
    async with sessions() as session:
        counts = await pir.fold_pir_desk_cards(session, now=NOW, read=read, lookup=_named_threat)
        await session.commit()
        return counts


@pytest.mark.integration
async def test_a_pre_signal_draft_card_on_a_not_relevant_threat_is_cancelled_by_the_platform() -> None:
    """approval:draft family: no desk signal names the draft; its staged threat's case is not relevant."""
    async with _database() as sessions:
        world = await _people(sessions)
        case_id = await _listener_case(sessions, world, state="resolved", resolution="not_relevant")
        draft = await _card(sessions, world, f"opencti:pir-desk:approval:draft:{DRAFT}")
        read = _reader(draft=pir.EntityRead(threats=((THREAT, "intrusion-set"),)))
        counts = await _repair(sessions, read)
        assert counts["cancelled_not_relevant"] == 1 and counts["unresolved"] == 0, counts
        async with sessions() as session:
            ended = await session.get(WorkItem, draft)
            assert ended is not None and ended.status == "cancelled" and fold.is_platform_cancel(ended.payload)
            assert str(case_id) in (ended.result or "") and ended.payload["ctem_case_id"] == str(case_id)
        again = await _repair(sessions, read)
        assert again["cancelled_not_relevant"] == again["unresolved"] == 0


@pytest.mark.integration
async def test_a_draft_card_naming_its_threat_is_linked_without_any_opencti_read() -> None:
    async with _database() as sessions:
        world = await _people(sessions)
        case_id = await _listener_case(sessions, world, state="resolved", resolution="fixed")
        draft = await _card(sessions, world, f"opencti:pir-desk:approval:draft:{DRAFT}", f"Stages threat {THREAT}.")
        read = _reader()
        counts = await _repair(sessions, read)
        assert counts["kept_closed"] == 1 and counts["unresolved"] == 0, counts
        assert read.calls == []  # type: ignore[attr-defined]
        async with sessions() as session:
            card = await session.get(WorkItem, draft)
            assert card is not None and card.payload["ctem_case_id"] == str(case_id)


@pytest.mark.integration
async def test_a_pre_signal_hits_card_opens_its_threat_case_and_is_linked() -> None:
    """followup:hits family: no signal and no case; the rule's threat opens its case as a desk hunt."""
    async with _database() as sessions:
        world = await _people(sessions)
        hits = await _card(sessions, world, f"opencti:pir-desk:followup:hits:{RULE}", "3 hits on host-1.")
        read = _reader(hits=pir.EntityRead(threats=((THREAT, "intrusion-set"),)))
        counts = await _repair(sessions, read)
        assert counts["opened"] == 1 and counts["unresolved"] == 0, counts
        async with sessions() as session:
            signal = (await session.execute(select(CtemSignal))).scalars().one()
            assert signal.dedupe_key == f"pir-desk:hunt:{THREAT}" and signal.case_id is not None
            assert signal.evidence.get("rule") == RULE
            case = await session.get(CtemCase, signal.case_id)
            assert case is not None and f"manual:threat/opencti:{THREAT}" in (case.keys or [])
            card = await session.get(WorkItem, hits)
            assert card is not None and card.status in WORK_ITEM_OPEN_STATUSES
            assert card.payload["ctem_case_id"] == str(case.id)
        again = await _repair(sessions, read)
        assert again["opened"] == again["unresolved"] == 0
        async with sessions() as session:
            assert len((await session.execute(select(CtemCase))).scalars().all()) == 1


@pytest.mark.integration
async def test_a_card_whose_draft_is_gone_is_recorded_unresolvable_once_and_never_holds_the_marker() -> None:
    async with _database() as sessions:
        world = await _people(sessions)
        draft = await _card(sessions, world, f"opencti:pir-desk:approval:draft:{DRAFT}")
        read = _reader(draft=pir.EntityRead(gone=f"draft {DRAFT} is gone (validated or deleted)"))
        counts = await _repair(sessions, read)
        assert counts["unresolvable"] == 1 and counts["unresolved"] == 0, counts
        async with sessions() as session:
            card = await session.get(WorkItem, draft)
            assert card is not None and card.status == "blocked" and card.needs_human
            assert card.payload[pir.UNRESOLVABLE_KEY]["version"] == pir.UPGRADE_REPAIR_VERSION
            assert "is gone" in card.description
        again = await _repair(sessions, read)
        assert again["unresolvable"] == 1 and again["unresolved"] == 0
        assert read.calls == ["draft"]  # type: ignore[attr-defined]


@pytest.mark.integration
async def test_an_unreadable_opencti_keeps_the_card_unresolved_with_its_reason() -> None:
    async with _database() as sessions:
        world = await _people(sessions)
        hits = await _card(sessions, world, f"opencti:pir-desk:followup:hits:{RULE}")
        read = _reader(hits=pir.EntityRead(error="no OpenCTI access for the card's person"))
        counts = await _repair(sessions, read)
        assert counts["unresolved"] == 1 and counts["unresolved_ids"] == [str(hits)]
        assert counts["unresolved_reasons"] == {"no OpenCTI access for the card's person": 1}
        async with sessions() as session:
            card = await session.get(WorkItem, hits)
            assert card is not None and pir.UNRESOLVABLE_KEY not in (card.payload or {})
