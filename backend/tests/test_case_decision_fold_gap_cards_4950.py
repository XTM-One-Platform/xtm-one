"""A detection desk gap card folds into its case's open decision through ``payload.ctem_case_id`` (#4950).

The gap card names its case only by ``payload.ctem_case_id`` (its key holds the asset id), so the
#4388 fold resolved no case and every missed technique raised its own card next to the decision.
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
from app.services import work_item_ctem_case as ctem_case
from app.services.company_managed_writes import person_writer
from tests.scratch_database import ALL_TABLES, scratch_database
from tests.work_item_owner import add_owner, owner_of

NOW = datetime(2026, 12, 11, 9, 0, tzinfo=UTC)
WRITER = person_writer(is_admin=False)
TECHNIQUES = ("T1059.001", "T1003.001", "T1547.001", "T1021.002")


def _gap_key(asset: uuid.UUID, technique: str) -> str:
    return f"openaev:detection-desk:gap:{asset}:{technique}:no_rule"


# -- pure ------------------------------------------------------------------------------------------


def test_case_id_of_reads_payload_ctem_case_id() -> None:
    case, other = uuid.uuid4(), uuid.uuid4()
    assert ctem_case.case_id_of("anything", {"ctem_case_id": str(case)}) == case
    assert ctem_case.case_id_of(_gap_key(uuid.uuid4(), "T1059"), {"ctem_case_id": str(case)}) == case
    # #5627: the explicit CTEM case link wins over payload.case_id (a PIR desk card carries the
    # OpenCTI PIR standing case there, not a CTEM case) and over a ctem: key.
    assert ctem_case.case_id_of("anything", {"case_id": str(other), "ctem_case_id": str(case)}) == case
    assert ctem_case.case_id_of(f"ctem:remediation:{other}", {"ctem_case_id": str(case)}) == case
    # Without an explicit link, payload.case_id then the ctem: key still name the case.
    assert ctem_case.case_id_of("anything", {"case_id": str(case)}) == case
    assert ctem_case.case_id_of(f"ctem:remediation:{case}", {}) == case
    assert ctem_case.case_id_of("anything", {"ctem_case_id": "nope"}) is None
    assert ctem_case.case_id_of("anything", {}) is None


async def test_four_gap_cards_fold_into_one_decision_idempotently(monkeypatch: pytest.MonkeyPatch) -> None:
    person, case_id, asset = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    decision = SimpleNamespace(
        id=uuid.uuid4(),
        payload={"ctem_case_id": str(case_id)},
        description="brief",
        last_activity_at=None,
        waits_for_user_id=person,
        title="Decide the remediation",
        status="blocked",
    )

    async def is_open(db: object, cid: uuid.UUID) -> bool:
        return cid == case_id

    async def decisions(db: object, cid: uuid.UUID) -> list[object]:
        return [decision] if cid == case_id else []

    monkeypatch.setattr(fold, "_case_is_open", is_open)
    monkeypatch.setattr(fold, "open_case_decisions", decisions)
    monkeypatch.setattr(fold, "note_line", lambda text_, now: text_)

    async def never_refiled(db: object, key: object, cid: object) -> None:
        return None

    monkeypatch.setattr(fold, "_refiled_before", never_refiled)
    for _ in range(2):
        for technique in TECHNIQUES:
            folded = await fold.fold_into_open_decision(
                None,
                key=_gap_key(asset, technique),
                payload={"ctem_case_id": str(case_id), "asset_id": str(asset), "technique": technique},
                title="Detection gap on case: Patch Chrome",
                description=f"Root cause: no_rule. {technique}",
                person=person,
                now=NOW,
            )
            assert folded is not None and folded.decision_id == decision.id
    assert decision.description.count("Folded into this decision") == len(TECHNIQUES)
    assert decision.payload[fold.FOLDED_KEYS_KEY] == [_gap_key(asset, t) for t in TECHNIQUES]


def test_the_boot_repair_runs_again_for_4950() -> None:
    # #5558 bumped it again (5558-2): the boot repair of 4950 runs with the wider fold.
    assert fold.UPGRADE_REPAIR_VERSION == "5611-5558-3"
    assert fold.UPGRADE_MARKER_KEY.endswith(":5611-5558-3")


# -- PostgreSQL ------------------------------------------------------------------------------------


@asynccontextmanager
async def _database() -> AsyncIterator[Any]:
    decision_hooks._HAS_TABLE.clear()
    async with scratch_database("foldgaps", tables=ALL_TABLES, extensions=("vector",)) as db:
        yield db.sessions


async def _world(sessions: Any, *, with_decision: bool = True) -> dict[str, Any]:
    org = Organization(id=uuid.uuid4(), name="Org", role="primary")
    user = User(id=uuid.uuid4(), email=f"g-{uuid.uuid4().hex[:8]}@test.local", full_name="G", hashed_password="x")
    async with sessions() as session:
        session.add_all([org, user])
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
        await session.flush()
        decision_id = None
        if with_decision:
            decision = WorkItem(
                id=uuid.uuid4(),
                user_id=user.id,
                title=f"Decide the remediation of {case.id}",
                description="brief",
                payload={"ctem_case_id": str(case.id)},
                status="blocked",
                priority="high",
                correlation_key=f"ctem:remediation:{case.id}",
                needs_human=True,
                waits_for_user_id=user.id,
                ask={"question": "Harden?", "options": [{"key": "A", "label": "Yes"}, {"key": "B", "label": "No"}]},
                source="agent",
                last_activity_at=NOW,
            )
            session.add(decision)
            decision_id = decision.id
        await session.commit()
    await add_owner(sessions, user.id)
    return {"user": user, "case": case.id, "decision": decision_id, "asset": uuid.uuid4()}


async def _gap_card(world: dict[str, Any], technique: str) -> dict:
    return await wi.create_work_item(
        user_id=str(world["user"].id),
        title="Detection gap on case: Harden EDR",
        description=f"Root cause: no_rule. Drafted rule for {technique}.",
        correlation_key=_gap_key(world["asset"], technique),
        payload={"ctem_case_id": str(world["case"]), "asset_id": str(world["asset"]), "technique": technique},
        # The desk files its own card (owner_agent_id = the desk), as ``_file_desk_gap`` does.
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


@pytest.mark.integration
async def test_four_gap_cards_on_a_waiting_case_leave_one_open_decision() -> None:
    async with _database() as sessions:
        world = await _world(sessions)
        answers = [await _gap_card(world, technique) for technique in TECHNIQUES]
        assert {a["folded_into"] for a in answers} == {str(world["decision"])}
        async with sessions() as session:
            gaps = (
                await session.execute(
                    select(WorkItem).where(WorkItem.correlation_key.like("openaev:detection-desk:gap:%"))
                )
            ).scalars()
            assert list(gaps) == []
            decision = await session.get(WorkItem, world["decision"])
            assert decision is not None
            for technique in TECHNIQUES:
                assert technique in decision.description
            waiting = select(WorkItem.id).where(
                WorkItem.status.in_(WORK_ITEM_OPEN_STATUSES), WorkItem.needs_human.is_(True)
            )
            assert set((await session.execute(waiting)).scalars()) == {world["decision"]}


@pytest.mark.integration
async def test_a_gap_card_on_a_case_with_no_open_decision_is_created() -> None:
    async with _database() as sessions:
        world = await _world(sessions, with_decision=False)
        created = await _gap_card(world, TECHNIQUES[0])
        assert "folded_into" not in created
        assert created["correlation_key"] == _gap_key(world["asset"], TECHNIQUES[0])


@pytest.mark.integration
async def test_the_boot_repair_folds_an_open_gap_card() -> None:
    async with _database() as sessions:
        world = await _world(sessions)
        async with sessions() as session:
            card = WorkItem(
                id=uuid.uuid4(),
                user_id=world["user"].id,
                title="Detection gap on case: Harden EDR",
                description="Gap filed before the fix.",
                payload={"ctem_case_id": str(world["case"]), "technique": TECHNIQUES[0]},
                status="blocked",
                priority="high",
                correlation_key=_gap_key(world["asset"], TECHNIQUES[0]),
                needs_human=True,
                waits_for_user_id=world["user"].id,
                source="agent",
                last_activity_at=NOW,
            )
            card_id = card.id
            session.add(card)
            await session.commit()
            counts = await fold.repair_case_decisions(session, now=NOW)
            await session.commit()
            assert counts["folded"] == 1
            session.expire_all()
            ended = await session.get(WorkItem, card_id)
            decision = await session.get(WorkItem, world["decision"])
            assert ended is not None and ended.status == "cancelled" and fold.is_platform_cancel(ended.payload)
            assert decision is not None and decision.status == "blocked" and decision.needs_human
            assert "Gap filed before the fix." in decision.description
            assert (await fold.repair_case_decisions(session, now=NOW))["folded"] == 0
