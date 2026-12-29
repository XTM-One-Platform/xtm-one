"""Every waiting PIR desk card lands in its CTEM case at boot, once per version (#4968, slice 2).

The desk's draft and hits cards are keyed on a draft or a rule, never a case, so the #4388 fold
never saw them. The boot repair resolves each card's case through the desk's OpenCTI signals and
links, folds or platform-cancels it; it never answers a card nor applies a draft.
"""

from __future__ import annotations

import dataclasses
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
from app.models.ctem_case import CtemCase, CtemCaseEvent
from app.models.ctem_signal import CtemSignal
from app.models.organization import Organization
from app.models.user import User
from app.models.work_item import WORK_ITEM_OPEN_STATUSES, WorkItem
from app.services import pir_desk_case_fold as pir
from app.services import work_item_case_decision_fold as fold
from app.services.ctem.scoping import scope_gate as gate
from app.services.ctem.scoping import threat_keys
from app.services.organization import profile as oc
from tests.scratch_database import ALL_TABLES, scratch_database
from tests.work_item_owner import add_owner

NOW = datetime(2026, 12, 11, 16, 0, tzinfo=UTC)
THREAT = "f1e2d3c4-b5a6-4978-8a6b-5c4d3e2f1a0b"
DRAFT = "d7a1b2c3-0000-4000-8000-aaaaaaaaaaaa"
RULE = "c0ffee00-1111-4222-8333-bbbbbbbbbbbb"


# -- pure ------------------------------------------------------------------------------------------


def test_card_of_key_reads_kind_and_subject() -> None:
    assert pir.card_of_key(f"opencti:pir-desk:approval:draft:{DRAFT}") == pir.Card("draft", DRAFT)
    assert pir.card_of_key(f"opencti:pir-desk:followup:hits:{RULE}") == pir.Card("hits", RULE)
    assert pir.card_of_key(f"opencti:pir-desk:followup:{THREAT}") == pir.Card("followup", THREAT)
    # The desk's state, a lost-case card and a short subject are no card.
    assert pir.card_of_key("opencti:pir-desk:state") is None
    assert pir.card_of_key("opencti:pir-desk:approval:lost:abc") is None
    assert pir.card_of_key("opencti:pir-desk:followup:hits:x") is None
    assert pir.card_of_key(None) is None


def test_with_case_and_linked_case() -> None:
    case = uuid.uuid4()
    payload = pir.with_case({"draft": DRAFT}, case)
    assert payload == {"draft": DRAFT, "ctem_case_id": str(case)}
    assert pir.linked_case(payload) == case
    assert pir.linked_case({"ctem_case_id": "nope"}) is None
    assert pir.linked_case(None) is None


def test_the_repair_has_its_own_version_marker() -> None:
    # #5088 bumps the version so the boot repair names and re-homes the cases 5074.1 opened; #5122 keeps it
    # (no repair of data only post-tag builds wrote).
    assert pir.UPGRADE_REPAIR_VERSION == "5088.2"
    assert pir.UPGRADE_MARKER_KEY.endswith(":5088.2")


def _hunt_facts(dedupe: str, **evidence: Any) -> gate.SignalFacts:
    return gate.SignalFacts(
        trigger_path="relevant_threat",
        lens="world",
        subject_kind="threat",
        subject_ref=THREAT,
        source_provider="opencti",
        source_external_id=THREAT,
        evidence=dict(evidence),
        dedupe_key=dedupe,
    )


def _empty_profile() -> Any:
    return oc.parse_profile({"prioritization_policy": {}})


def test_a_pir_desk_hunt_on_an_unresolvable_threat_opens_a_case_reach_unproven() -> None:
    """Slice 3: the threat reaches no asset, yet the desk's hunt opens its case on the OpenCTI id."""
    decision = gate.decide(_empty_profile(), _hunt_facts(f"pir-desk:hunt:{THREAT}", pir="PIR-1"), today=NOW.date())
    assert decision.outcome == "case" and decision.state == "confirmed"
    assert decision.record["reason_code"] == gate.PIR_DESK_HUNT_CODE
    assert decision.record["reconcile"]["reach"] == "unproven"
    assert decision.severity == "P3" and decision.record["sla_hours"]


def test_a_pir_desk_hunt_whose_threat_read_failed_is_complete() -> None:
    """#6237: the hunt opens its case on the threat's id whatever its software read says: never left waiting."""
    facts = gate.SignalFacts(
        trigger_path="relevant_threat",
        lens="world",
        subject_kind="threat",
        subject_ref=THREAT,
        source_provider="opencti",
        source_external_id=THREAT,
        evidence={"stix_type": "intrusion-set"},
        dedupe_key=f"pir-desk:hunt:{THREAT}",
        threat_lookup=gate.LOOKUP_NOT_READ,
    )
    decision = gate.decide(_empty_profile(), facts, today=NOW.date())
    assert decision.record["reason_code"] == gate.PIR_DESK_HUNT_CODE
    assert decision.record["reconcile"]["threat_lookup"] == gate.LOOKUP_NOT_READ
    assert decision.record["incomplete"] is False
    # Any other threat whose read failed is still left incomplete (retried, kept New).
    other = gate.decide(_empty_profile(), dataclasses.replace(facts, dedupe_key=""), today=NOW.date())
    assert other.record["incomplete"] is True


def test_any_other_unresolved_threat_still_waits_for_validation() -> None:
    # #5178: a pir-desk:hits: signal waits on pir_desk_hits_no_case instead (test_pir_desk_hits_join_threat_case_5178).
    for dedupe in ("", "pir-desk:hunt:", "pir-desk:hits:", f"listener:{THREAT}"):
        decision = gate.decide(_empty_profile(), _hunt_facts(dedupe), today=NOW.date())
        assert decision.outcome == "to_validate" and decision.record["reason_code"] == "subject_unresolved", dedupe
    assert not gate.pir_desk_hunt("github", "threat", f"pir-desk:hunt:{THREAT}")
    assert not gate.pir_desk_hunt("opencti", "asset", f"pir-desk:hunt:{THREAT}")


def test_a_hunt_signal_keys_its_case_on_the_opencti_id_without_a_stix_type() -> None:
    """#4953 keying: one case per OpenCTI id, the stix_type absent from the desk's evidence."""
    signal = SimpleNamespace(
        source_provider="opencti",
        subject_kind="threat",
        source_external_id=None,
        evidence={"pir": "PIR-1"},
        dedupe_key=f"pir-desk:hunt:{THREAT}",
    )
    assert threat_keys.opencti_threat_key(signal, "manual") == f"manual:threat/opencti:{THREAT}"
    signal.dedupe_key = ""
    assert threat_keys.opencti_threat_key(signal, "manual") == ""


# -- PostgreSQL ------------------------------------------------------------------------------------


@asynccontextmanager
async def _database() -> AsyncIterator[Any]:
    decision_hooks._HAS_TABLE.clear()
    async with scratch_database("pirfold", tables=ALL_TABLES, extensions=("vector",)) as db:
        yield db.sessions


async def _world(sessions: Any, *, state: str = "waiting_decision", resolution: str | None = None) -> dict[str, Any]:
    org = Organization(id=uuid.uuid4(), name="Org", role="primary")
    user = User(id=uuid.uuid4(), email=f"p-{uuid.uuid4().hex[:8]}@test.local", full_name="P", hashed_password="x")
    async with sessions() as session:
        session.add_all([org, user])
        await session.flush()
        case = CtemCase(
            organization_id=org.id,
            vertical="cyber",
            title="Respond to APT-X",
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
                organization_id=org.id,
                trigger_path="relevant_threat",
                lens="world",
                source_provider="opencti",
                source_external_id=THREAT,
                subject_kind="threat",
                subject_ref=THREAT,
                evidence={"stix_type": "intrusion-set", "draft": DRAFT, "rules": [RULE]},
                dedupe_key=f"pir-desk:hunt:{THREAT}",
                state="case_opened",
                case_id=case.id,
                recorded_via="tool",
                recorded_by=str(user.id),
            )
        )
        await session.commit()
    await add_owner(sessions, user.id)
    return {"user": user, "case": case.id}


async def _card(sessions: Any, world: dict[str, Any], key: str, text_: str) -> uuid.UUID:
    async with sessions() as session:
        card = WorkItem(
            id=uuid.uuid4(),
            user_id=world["user"].id,
            title="Validate the hunt package",
            description=text_,
            payload={},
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


async def _decision(sessions: Any, world: dict[str, Any]) -> uuid.UUID:
    async with sessions() as session:
        decision = WorkItem(
            id=uuid.uuid4(),
            user_id=world["user"].id,
            title="Decide the response",
            description="brief",
            payload={"ctem_case_id": str(world["case"])},
            status="blocked",
            priority="high",
            correlation_key=f"ctem:remediation:{world['case']}",
            needs_human=True,
            waits_for_user_id=world["user"].id,
            ask={"question": "Respond?", "options": [{"key": "A", "label": "Yes"}, {"key": "B", "label": "No"}]},
            source="agent",
            last_activity_at=NOW,
        )
        session.add(decision)
        await session.commit()
        return decision.id


async def _repair(sessions: Any) -> dict[str, Any]:
    async with sessions() as session:
        counts = await pir.fold_pir_desk_cards(session, now=NOW)
        await session.commit()
        return counts


@pytest.mark.integration
async def test_cards_on_an_open_case_fold_into_its_decision_and_the_rest_are_linked() -> None:
    async with _database() as sessions:
        world = await _world(sessions)
        decision_id = await _decision(sessions, world)
        draft = await _card(sessions, world, f"opencti:pir-desk:approval:draft:{DRAFT}", "Draft package text.")
        counts = await _repair(sessions)
        assert counts["folded"] == 1 and counts["unresolved"] == 0
        async with sessions() as session:
            ended = await session.get(WorkItem, draft)
            decision = await session.get(WorkItem, decision_id)
            assert ended is not None and ended.status == "cancelled" and fold.is_platform_cancel(ended.payload)
            assert str(world["case"]) in (ended.result or "")
            assert ended.payload["ctem_case_id"] == str(world["case"])
            assert decision is not None and "Draft package text." in decision.description
        # Idempotent: a second pass changes nothing.
        again = await _repair(sessions)
        assert again["folded"] == again["linked"] == 0


@pytest.mark.integration
async def test_a_card_with_no_open_decision_is_linked_to_its_case() -> None:
    async with _database() as sessions:
        world = await _world(sessions)
        hits = await _card(sessions, world, f"opencti:pir-desk:followup:hits:{RULE}", "3 hits on host-1.")
        counts = await _repair(sessions)
        assert counts["linked"] == 1
        async with sessions() as session:
            card = await session.get(WorkItem, hits)
            assert card is not None and card.status in WORK_ITEM_OPEN_STATUSES
            assert card.payload["ctem_case_id"] == str(world["case"])
        assert (await _repair(sessions))["linked"] == 0


@pytest.mark.integration
async def test_a_draft_on_a_not_relevant_case_is_ended_by_the_platform_and_hits_stay_as_a_new_fact() -> None:
    async with _database() as sessions:
        world = await _world(sessions, state="resolved", resolution="not_relevant")
        draft = await _card(sessions, world, f"opencti:pir-desk:approval:draft:{DRAFT}", "Package.")
        hits = await _card(sessions, world, f"opencti:pir-desk:followup:hits:{RULE}", "Hits.")
        counts = await _repair(sessions)
        assert counts["cancelled_not_relevant"] == 1 and counts["kept_new_fact"] == 1
        async with sessions() as session:
            ended = await session.get(WorkItem, draft)
            kept = await session.get(WorkItem, hits)
            assert ended is not None and ended.status == "cancelled" and fold.is_platform_cancel(ended.payload)
            assert kept is not None and kept.status in WORK_ITEM_OPEN_STATUSES and kept.needs_human
            notes = (
                await session.execute(select(CtemCaseEvent).where(CtemCaseEvent.case_id == world["case"]))
            ).scalars()
            assert len([n for n in notes if n.kind == "note"]) == 2
        again = await _repair(sessions)
        assert again["cancelled_not_relevant"] == again["kept_new_fact"] == 0


@pytest.mark.integration
async def test_a_parked_hunt_signal_on_an_unresolvable_threat_opens_its_case_and_takes_the_card() -> None:
    """Slice 3 acceptance (ticket on build 6bdcfef): a hunt signal parked to_validate / subject_unresolved
    with no case is decided again, opens the threat's case on its OpenCTI id, and the card is linked."""
    async with _database() as sessions:
        org = Organization(id=uuid.uuid4(), name="Org", role="primary")
        user = User(id=uuid.uuid4(), email=f"p-{uuid.uuid4().hex[:8]}@test.local", full_name="P", hashed_password="x")
        async with sessions() as session:
            session.add_all([org, user])
            await session.flush()
            session.add(
                CtemSignal(
                    organization_id=org.id,
                    trigger_path="relevant_threat",
                    lens="world",
                    source_provider="opencti",
                    source_external_id=THREAT,
                    subject_kind="threat",
                    subject_ref=THREAT,
                    evidence={"pir": "PIR-1", "draft": DRAFT, "pir_flagged": True},
                    dedupe_key=f"pir-desk:hunt:{THREAT}",
                    state="to_validate",
                    decision={"outcome": "to_validate", "reason_code": "subject_unresolved"},
                    recorded_via="tool",
                    recorded_by=str(user.id),
                )
            )
            await session.commit()
        await add_owner(sessions, user.id)
        world = {"user": user}
        draft = await _card(sessions, world, f"opencti:pir-desk:approval:draft:{DRAFT}", "Package.")
        counts = await _repair(sessions)
        assert counts["opened"] == 1 and counts["unresolved"] == 0, counts
        async with sessions() as session:
            signal = (await session.execute(select(CtemSignal))).scalars().one()
            assert signal.case_id is not None and signal.decision["reason_code"] == gate.PIR_DESK_HUNT_CODE
            case = await session.get(CtemCase, signal.case_id)
            assert case is not None and f"manual:threat/opencti:{THREAT}" in (case.keys or [])
            card = await session.get(WorkItem, draft)
            assert card is not None and card.payload["ctem_case_id"] == str(case.id)
        again = await _repair(sessions)
        assert again["opened"] == again["unresolved"] == 0


@pytest.mark.integration
async def test_a_card_with_no_case_is_left_and_counted_unresolved() -> None:
    async with _database() as sessions:
        world = await _world(sessions)
        orphan = await _card(sessions, world, f"opencti:pir-desk:approval:draft:{uuid.uuid4()}", "Unknown draft.")
        counts = await _repair(sessions)
        assert counts["unresolved"] == 1 and counts["unresolved_ids"] == [str(orphan)]
        async with sessions() as session:
            card = await session.get(WorkItem, orphan)
            assert card is not None and card.status == "blocked" and "ctem_case_id" not in (card.payload or {})
