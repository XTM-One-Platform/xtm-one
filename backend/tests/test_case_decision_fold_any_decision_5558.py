"""One case, one decision for the person, whatever order and key the cards come in (#5558).

The #4388 fold found a case's decision only by a ``ctem:<what>:<case id>`` key, for the same person,
and only when the decision existed before the card. Here: a decision naming its case in its payload
(the per-rule production change decision of #5530), a decision routed to another person (#5195), a
decision filed after the cards, the contradiction stated, the distinct gap titles and the boot repair.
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
from app.models.organization import Organization
from app.models.user import User
from app.models.work_item import WORK_ITEM_OPEN_STATUSES, WorkItem
from app.services import work_item as wi
from app.services import work_item_case_decision_fold as fold
from app.services.company_managed_writes import person_writer
from app.services.ctem.cases.detection_gap_merge import gap_card_title
from tests.scratch_database import ALL_TABLES, scratch_database
from tests.work_item_owner import add_owner, owner_of

NOW = datetime(2026, 12, 15, 9, 0, tzinfo=UTC)
WRITER = person_writer(is_admin=False)
TECHNIQUES = ("T1059.001", "T1003.001")
ASK = {
    "question": "Decide?",
    "context": "The case's decision.",
    "options": [{"key": "A", "label": "Yes"}, {"key": "B", "label": "No"}],
    "recommendation": "A",
}


def _gap_key(asset: uuid.UUID, technique: str) -> str:
    return f"openaev:detection-desk:gap:{asset}:{technique}:no_rule"


# -- pure ------------------------------------------------------------------------------------------


def test_a_rule_decision_serves_the_cases_its_changes_name() -> None:
    case, other = uuid.uuid4(), uuid.uuid4()
    key = "ctem:production-change:rule:r-1"
    assert fold.decision_serves_case(key, {"changes": [{"case_id": str(case)}]}, case)
    assert fold.decision_serves_case(key, {"ctem_case_id": str(case)}, case)
    assert not fold.decision_serves_case(key, {"changes": [{"case_id": str(other)}]}, case)
    assert fold.decision_serves_case(f"ctem:remediation:{case}", {}, case)
    assert fold.decision_serves_case("ctem:validation:run-7", {"ctem_case_id": str(case)}, case)
    # A card that is no ctem: gate is never a decision of the case.
    assert not fold.decision_serves_case(_gap_key(uuid.uuid4(), "T1"), {"ctem_case_id": str(case)}, case)


def test_the_persons_decision_first_else_the_cases_oldest() -> None:
    me, routed = uuid.uuid4(), uuid.uuid4()
    first = SimpleNamespace(waits_for_user_id=routed, user_id=routed)
    mine = SimpleNamespace(waits_for_user_id=me, user_id=me)
    assert fold.pick_decision([first, mine], me) is mine
    assert fold.pick_decision([first], me) is first
    assert fold.pick_decision([], me) is None


def test_a_contradiction_on_one_technique_is_stated() -> None:
    decision = {"changes": [{"technique": "t1059.001", "root_cause": "no_rule"}]}
    line = fold.contradiction_line({"technique": "T1059.001", "root_cause": "no_response"}, decision)
    assert line and "T1059.001" in line and "no_rule" in line and "no_response" in line
    assert fold.contradiction_line({"technique": "T1059.001", "root_cause": "no_rule"}, decision) is None
    assert fold.contradiction_line({"technique": "T9999", "root_cause": "no_rule"}, decision) is None
    assert fold.contradiction_line(None, decision) is None


def test_execution_faults_and_repairs_never_fold() -> None:
    assert fold.never_folded("openaev:detection-desk:execution-failure:inj:case")
    assert fold.never_folded("openaev:detection-desk:execution-repair:abc")
    assert fold.never_folded("ctem:validation:abc")
    assert not fold.never_folded(_gap_key(uuid.uuid4(), "T1"))


def test_two_gap_cards_of_one_case_have_distinct_titles() -> None:
    a = gap_card_title("Harden EDR", "T1059.001", "no_rule")
    b = gap_card_title("Harden EDR", "T1003.001", "no_response")
    assert a != b and "T1059.001" in a and "no rule" in a and "Harden EDR" in a
    assert gap_card_title("Harden EDR", None) == "Detection gap on case: Harden EDR"
    long = gap_card_title("x" * 500, "T1")
    assert len(long) == 200 and long.startswith("Detection gap T1")


def test_the_boot_repair_runs_again_for_5558() -> None:
    assert fold.UPGRADE_REPAIR_VERSION == "5611-5558-3"
    assert fold.UPGRADE_MARKER_KEY.endswith(":5611-5558-3")


# -- PostgreSQL ------------------------------------------------------------------------------------


@asynccontextmanager
async def _database() -> AsyncIterator[Any]:
    decision_hooks._HAS_TABLE.clear()
    async with scratch_database("fold5558", tables=ALL_TABLES, extensions=("vector",)) as db:
        yield db.sessions


async def _world(sessions: Any) -> dict[str, Any]:
    org = Organization(id=uuid.uuid4(), name="Org", role="primary")
    users = [
        User(id=uuid.uuid4(), email=f"f-{uuid.uuid4().hex[:8]}@test.local", full_name=n, hashed_password="x")
        for n in ("Desk owner", "Case owner")
    ]
    async with sessions() as session:
        session.add_all([org, *users])
        await session.flush()
        case = CtemCase(
            organization_id=org.id,
            vertical="cyber",
            title="Harden EDR",
            remediation_kind="upgrade",
            keys=["upgrade:edr@1"],
            pinned_issues=[],
            state="waiting_decision",
            state_since=NOW,
        )
        session.add(case)
        await session.commit()
    for user in users:
        await add_owner(sessions, user.id)
    return {"user": users[0], "owner": users[1], "case": case.id, "asset": uuid.uuid4()}


async def _gap_card(world: dict[str, Any], technique: str, cause: str = "no_rule") -> dict[str, Any]:
    return await wi.create_work_item(
        user_id=str(world["user"].id),
        title=gap_card_title("Harden EDR", technique, cause),
        description=f"Root cause: {cause}. Drafted rule for {technique}: process where name == x",
        correlation_key=_gap_key(world["asset"], technique),
        payload={
            "ctem_case_id": str(world["case"]),
            "asset_id": str(world["asset"]),
            "technique": technique,
            "root_cause": cause,
        },
        owner_agent_id=owner_of(world["user"].id),
        needs_human=True,
        ask={
            "question": "Deploy the drafted detection rule?",
            "options": [{"key": "done", "label": "Done"}, {"key": "declined", "label": "Declined"}],
            "recommendation": "done",
            "context": "A detection gap of the case.",
        },
        writer=WRITER,
    )


async def _decision(
    world: dict[str, Any], key: str, payload: dict[str, Any], *, person: User | None = None
) -> dict[str, Any]:
    who = person or world["user"]
    return await wi.create_work_item(
        user_id=str(who.id),
        title="Decide the case",
        description="brief",
        correlation_key=key,
        payload=payload,
        owner_agent_id=owner_of(who.id),
        needs_human=True,
        ask=ASK,
        writer=person_writer(is_admin=False),
    )


async def _waiting(sessions: Any) -> set[uuid.UUID]:
    async with sessions() as session:
        rows = await session.execute(
            select(WorkItem.id).where(WorkItem.status.in_(WORK_ITEM_OPEN_STATUSES), WorkItem.needs_human.is_(True))
        )
        return set(rows.scalars())


@pytest.mark.integration
async def test_gap_cards_filed_before_the_case_decision_fold_into_it() -> None:
    async with _database() as sessions:
        world = await _world(sessions)
        cards = [await _gap_card(world, t) for t in TECHNIQUES]
        assert all("folded_into" not in c for c in cards)
        made = await _decision(world, f"ctem:remediation:{world['case']}", {"ctem_case_id": str(world["case"])})
        assert await _waiting(sessions) == {uuid.UUID(made["id"])}
        async with sessions() as session:
            decision = await session.get(WorkItem, uuid.UUID(made["id"]))
            assert decision is not None
            for technique in TECHNIQUES:
                assert technique in decision.description
            assert "process where name == x" in decision.description
            for card in cards:
                ended = await session.get(WorkItem, uuid.UUID(card["id"]))
                assert ended is not None and ended.status == "cancelled" and fold.is_platform_cancel(ended.payload)
                # Never an answer given for the person.
                assert not (ended.payload or {}).get("answer")


@pytest.mark.integration
async def test_gap_cards_fold_into_a_rule_decision_naming_the_case_in_its_payload() -> None:
    async with _database() as sessions:
        world = await _world(sessions)
        rule = await _decision(
            world,
            "ctem:production-change:rule:edr-rule-1",
            {
                "ctem_case_id": str(world["case"]),
                "changes": [{"case_id": str(world["case"]), "technique": TECHNIQUES[0], "root_cause": "no_response"}],
            },
        )
        after = await _gap_card(world, TECHNIQUES[0], "no_rule")
        assert after["folded_into"] == rule["id"]
        assert await _waiting(sessions) == {uuid.UUID(rule["id"])}
        async with sessions() as session:
            decision = await session.get(WorkItem, uuid.UUID(rule["id"]))
            assert decision is not None and "Contradiction on T1059.001" in decision.description


@pytest.mark.integration
async def test_a_case_joining_a_rule_decision_folds_its_earlier_cards(monkeypatch: pytest.MonkeyPatch) -> None:
    async with _database() as sessions:
        from app.core import database

        monkeypatch.setattr(database, "async_session", sessions)
        world = await _world(sessions)
        other = uuid.uuid4()
        rule = await _decision(
            world,
            "ctem:production-change:rule:edr-rule-3",
            {"ctem_case_id": str(other), "changes": [{"case_id": str(other)}]},
        )
        card = await _gap_card(world, TECHNIQUES[0])
        assert "folded_into" not in card
        async with sessions() as session:
            stored = await session.get(WorkItem, uuid.UUID(rule["id"]))
            assert stored is not None
            joined = [{"case_id": str(other)}, {"case_id": str(world["case"])}]
            stored.payload = {**(stored.payload or {}), "changes": joined}
            await session.commit()
        assert await fold.absorb_joined_case(rule["id"], world["case"], now=NOW) == 1
        assert await _waiting(sessions) == {uuid.UUID(rule["id"])}
        # Idempotent: nothing left to fold.
        assert await fold.absorb_joined_case(rule["id"], world["case"], now=NOW) == 0


@pytest.mark.integration
async def test_a_gap_card_folds_into_the_decision_routed_to_another_person() -> None:
    async with _database() as sessions:
        world = await _world(sessions)
        made = await _decision(
            world, f"ctem:validation:{world['case']}", {"case_id": str(world["case"])}, person=world["owner"]
        )
        card = await _gap_card(world, TECHNIQUES[1])
        assert card["folded_into"] == made["id"]
        assert await _waiting(sessions) == {uuid.UUID(made["id"])}


@pytest.mark.integration
async def test_the_boot_repair_folds_open_duplicates_without_losing_text() -> None:
    async with _database() as sessions:
        world = await _world(sessions)
        async with sessions() as session:
            decision = WorkItem(
                id=uuid.uuid4(),
                user_id=world["owner"].id,
                title="Production change on a detection rule",
                description="brief",
                payload={"changes": [{"case_id": str(world["case"])}]},
                status="blocked",
                priority="high",
                correlation_key="ctem:production-change:rule:edr-rule-2",
                needs_human=True,
                waits_for_user_id=world["owner"].id,
                source="agent",
                last_activity_at=NOW,
            )
            cards = [
                WorkItem(
                    id=uuid.uuid4(),
                    user_id=world["user"].id,
                    title=gap_card_title("Harden EDR", t),
                    description=f"Drafted rule text {t}.",
                    payload={"ctem_case_id": str(world["case"]), "technique": t},
                    status="blocked",
                    priority="high",
                    correlation_key=_gap_key(world["asset"], t),
                    needs_human=True,
                    waits_for_user_id=world["user"].id,
                    source="agent",
                    last_activity_at=NOW,
                )
                for t in TECHNIQUES
            ]
            card_ids = [card.id for card in cards]
            decision_id = decision.id
            session.add_all([decision, *cards])
            await session.commit()
            counts = await fold.repair_case_decisions(session, now=NOW)
            await session.commit()
            assert counts["folded"] == len(TECHNIQUES)
            session.expire_all()
            kept = await session.get(WorkItem, decision_id)
            assert kept is not None and kept.status == "blocked" and kept.needs_human
            for t in TECHNIQUES:
                assert f"Drafted rule text {t}." in kept.description
            for card_id in card_ids:
                ended = await session.get(WorkItem, card_id)
                assert ended is not None and ended.status == "cancelled" and fold.is_platform_cancel(ended.payload)
            assert (await fold.repair_case_decisions(session, now=NOW))["folded"] == 0
