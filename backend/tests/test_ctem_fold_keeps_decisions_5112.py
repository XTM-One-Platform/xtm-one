"""#5112: the container-case fold keeps the decisions, validations and state of the case it re-homes.

The #5088 fold merged a case keyed on an OpenCTI report into the case of the threat the report
holds (opened in the same instant when none existed) with the #4379 duplicate merge: the survivor
kept its own ``new`` state, lost the validations, and the open remediation decision, the
detection-gap items and the loop item were cancelled while ``waiting_on`` still named the gate.
The fold now re-keys the container case in place when no threat case exists, and otherwise merges
with ``carry_work``; a person's merge keeps #4379. A boot repair restores the cases already hit.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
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
from app.models.work_item import WorkItem
from app.services import ctem_case_loop as loop
from app.services import ctem_cases_store as store
from app.services import ctem_fold_merge_repair as repair
from app.services import pir_desk_case_fold as pir
from tests.scratch_database import ALL_TABLES, scratch_database
from tests.work_item_owner import add_owner

NOW = datetime(2026, 12, 12, 5, 0, tzinfo=UTC)
EARLIER = NOW - timedelta(days=1)
THREAT = "a1b2c3d4-e5f6-4071-8a9b-0c1d2e3f4a5b"
REPORT = "4e9f0a11-7777-4777-8777-aaaaaaaaaaaa"
GATE = "ctem.remediation.decision"
VALIDATION = {
    "provider": "openaev",
    "kind": "validation",
    "ref": "sim-1",
    "result": "failed",
    "at": EARLIER.isoformat(),
}

ENTITIES = {
    THREAT: pir.Entity(oid=THREAT, entity_type="intrusion-set", name="APT-Y"),
    REPORT: pir.Entity(
        oid=REPORT,
        entity_type="report",
        name="Q4 report",
        container=True,
        threats=((THREAT, "intrusion-set", "APT-Y"),),
    ),
}


async def _lookup(db: Any, reader: uuid.UUID, oid: str) -> pir.Entity:
    return ENTITIES.get(oid, pir.Entity(oid=oid, missing=True))


# -- pure ------------------------------------------------------------------------------------------


def test_the_container_key_is_written_for_the_threat_once() -> None:
    keys = [f"manual:threat/opencti:{REPORT}", f"manual:threat/opencti:{THREAT}", "other:key"]
    assert pir.rekeyed_to_threat(keys, REPORT, THREAT) == [f"manual:threat/opencti:{THREAT}", "other:key"]


def test_further_state_reads_only_open_states_in_order() -> None:
    assert store.further_state("waiting_decision", "new")
    assert not store.further_state("new", "waiting_decision")
    assert not store.further_state("resolved", "new") and not store.further_state("validating", "resolved")


def test_carried_validations_add_the_missing_entries_once() -> None:
    other = {**VALIDATION, "ref": "sim-2"}
    assert store.carried_validations([VALIDATION], [VALIDATION, other]) == [VALIDATION, other]


def test_the_repair_reads_the_state_and_validations_before_the_merge() -> None:
    rows = [
        SimpleNamespace(kind="state", to_value="analyzing", at=EARLIER - timedelta(hours=2)),
        SimpleNamespace(kind="state", to_value="waiting_decision", at=EARLIER),
        SimpleNamespace(kind="state", to_value="new", at=NOW + timedelta(minutes=1)),
        SimpleNamespace(kind="validation", to_value="failed", evidence="openaev:sim-1", at=EARLIER),
    ]
    assert repair.state_before(rows, NOW) == "waiting_decision"
    (restored,) = repair.restored_validations(rows, NOW)
    assert (restored["provider"], restored["ref"], restored["result"]) == ("openaev", "sim-1", "failed")


# -- PostgreSQL ------------------------------------------------------------------------------------


@asynccontextmanager
async def _database() -> AsyncIterator[Any]:
    decision_hooks._HAS_TABLE.clear()
    async with scratch_database("ctemfold5112", tables=ALL_TABLES, extensions=("vector",)) as db:
        yield db.sessions


async def _world(sessions: Any, *, threat_case: bool, threat_state: str = "new") -> dict[str, Any]:
    """A report-keyed case in ``waiting_decision`` with a validation, its gate decision, 2 gap items and its loop item."""
    org = Organization(id=uuid.uuid4(), name="Org", role="primary")
    user = User(id=uuid.uuid4(), email=f"p-{uuid.uuid4().hex[:8]}@test.local", full_name="P", hashed_password="x")
    async with sessions() as session:
        session.add_all([org, user])
        await session.commit()
    await add_owner(sessions, user.id)
    async with sessions() as session:
        case = CtemCase(
            organization_id=org.id,
            vertical="cyber",
            title=f"Respond to {REPORT}",
            remediation_kind="manual",
            keys=[f"manual:threat/opencti:{REPORT}"],
            pinned_issues=[],
            state="waiting_decision",
            state_since=EARLIER,
            validations=[dict(VALIDATION)],
            risk_expected_loss=125000.0,
            risk_currency="EUR",
        )
        session.add(case)
        threat = None
        if threat_case:
            threat = CtemCase(
                organization_id=org.id,
                vertical="cyber",
                title="Respond to APT-Y",
                remediation_kind="manual",
                keys=[f"manual:threat/opencti:{THREAT}"],
                pinned_issues=[],
                state=threat_state,
                state_since=EARLIER,
            )
            session.add(threat)
        await session.flush()
        session.add(
            CtemCaseEvent(case_id=case.id, actor="system", kind="gate", from_value=GATE, to_value="waited", at=EARLIER)
        )
        session.add(
            CtemSignal(
                organization_id=org.id,
                trigger_path="relevant_threat",
                lens="world",
                source_provider="opencti",
                source_external_id=REPORT,
                subject_kind="threat",
                subject_ref=REPORT,
                evidence={
                    "pir_desk_card": f"opencti:pir-desk:followup:{REPORT}",
                    "recorded_by": "pir-desk-case-fold 5074.1",
                },
                dedupe_key=f"pir-desk:hunt:{REPORT}",
                state="case_opened",
                case_id=case.id,
                recorded_via="listener",
                recorded_by="system",
            )
        )
        items = {
            "gate": WorkItem(
                user_id=user.id,
                title="Decide the remediation",
                correlation_key=f"ctem:remediation:{case.id}",
                status="blocked",
                needs_human=True,
                ask={"question": "Fix?", "options": [{"key": "A", "label": "Yes"}, {"key": "B", "label": "No"}]},
            ),
            "gap1": WorkItem(
                user_id=user.id,
                title="Gap 1",
                correlation_key=f"ctem:detection-gap:t1:{case.id}",
                status="blocked",
                needs_human=True,
                payload={"ctem_case_id": str(case.id)},
            ),
            "gap2": WorkItem(
                user_id=user.id,
                title="Gap 2",
                correlation_key=f"ctem:detection-gap:t2:{case.id}",
                status="blocked",
                needs_human=True,
                payload={"ctem_case_id": str(case.id)},
            ),
            "loop": WorkItem(user_id=user.id, title="Loop", correlation_key=f"ctem-loop:case:{case.id}", status="open"),
        }
        session.add_all(items.values())
        # The PIR desk card the fold reads the entity as (its person).
        session.add(
            WorkItem(
                user_id=user.id,
                title="PIR desk card",
                correlation_key=f"opencti:pir-desk:followup:{REPORT}",
                status="blocked",
                needs_human=True,
                waits_for_user_id=user.id,
                payload={"ctem_case_id": str(case.id)},
            )
        )
        await session.commit()
        return {
            "org": org.id,
            "user": user,
            "case": case.id,
            "threat": threat.id if threat else None,
            "items": {name: i.id for name, i in items.items()},
        }


async def _fold(sessions: Any) -> tuple[dict[str, Any], loop.PendingEvents]:
    pending = loop.PendingEvents()
    async with sessions() as session:
        counts = await pir.backfill_fold_cases(session, None, NOW, lookup=_lookup, pending=pending)
        await session.commit()
    return counts, pending


async def _the_threat_case(sessions: Any) -> CtemCase:
    async with sessions() as session:
        cases: list[CtemCase] = list((await session.execute(select(CtemCase))).scalars().all())
    found: list[CtemCase] = [c for c in cases if f"manual:threat/opencti:{THREAT}" in (c.keys or [])]
    assert len(found) == 1, [c.keys for c in cases]
    assert not any(REPORT in str(k) for c in cases for k in c.keys or [])
    return found[0]


async def _assert_kept(sessions: Any, world: dict[str, Any], survivor: CtemCase) -> None:
    from app.services import ctem_gate_answer as answers

    assert survivor.state == "waiting_decision"
    assert [(v["provider"], v["ref"], v["result"]) for v in survivor.validations] == [("openaev", "sim-1", "failed")]
    assert survivor.risk_expected_loss == 125000.0
    async with sessions() as session:
        for name, item_id in world["items"].items():
            item = await session.get(WorkItem, item_id)
            assert item is not None and item.status not in ("cancelled", "done"), (name, item.status, item.result)
            assert str(survivor.id) in item.correlation_key, (name, item.correlation_key)
        gaps = [await session.get(WorkItem, world["items"][n]) for n in ("gap1", "gap2")]
        assert all(g is not None and g.payload["ctem_case_id"] == str(survivor.id) for g in gaps)
        rows = (
            (await session.execute(select(CtemCaseEvent).where(CtemCaseEvent.case_id == survivor.id))).scalars().all()
        )
    # waiting_on stays consistent: the gate still waits, and its decision is open on the survivor.
    assert [w.from_value for w in answers.unpaired_gates(rows)] == [GATE]


@pytest.mark.integration
async def test_a_case_with_no_threat_case_is_rekeyed_in_place() -> None:
    async with _database() as sessions:
        world = await _world(sessions, threat_case=False)
        counts, pending = await _fold(sessions)
        assert counts["merged"] == 1, counts
        survivor = await _the_threat_case(sessions)
        assert survivor.id == world["case"] and survivor.title == "Respond to APT-Y"
        await _assert_kept(sessions, world, survivor)
        assert [name for name, _data, _id in pending.items] == [loop.CASE_RESCOPE_REQUESTED]


@pytest.mark.integration
async def test_a_case_merged_into_a_new_threat_case_carries_its_work_and_state() -> None:
    async with _database() as sessions:
        world = await _world(sessions, threat_case=True)
        counts, pending = await _fold(sessions)
        assert counts["merged"] == 1, counts
        survivor = await _the_threat_case(sessions)
        assert survivor.id == world["threat"]
        await _assert_kept(sessions, world, survivor)
        assert [name for name, _data, _id in pending.items] == [loop.CASE_REOPENED]


@pytest.mark.integration
async def test_a_merge_into_a_closed_threat_case_cancels_the_work_it_cannot_run() -> None:
    async with _database() as sessions:
        world = await _world(sessions, threat_case=True, threat_state="resolved")
        async with sessions() as session:
            await store.merge_cases(
                session,
                organization_id=world["org"],
                vertical="cyber",
                target_id=world["threat"],
                source_ids=[world["case"]],
                actor="system",
                now=NOW,
                carry_work=True,
            )
            await session.commit()
        async with sessions() as session:
            for name, item_id in world["items"].items():
                item = await session.get(WorkItem, item_id)
                assert item is not None and item.status == "cancelled", (name, item.status if item else None)
            survivor = await session.get(CtemCase, world["threat"])
            assert survivor is not None and survivor.state == "resolved"
            # The record is still carried: the evidence is never lost.
            assert [v["ref"] for v in survivor.validations] == ["sim-1"]
            rows = (
                (await session.execute(select(CtemCaseEvent).where(CtemCaseEvent.case_id == world["threat"])))
                .scalars()
                .all()
            )
        from app.services import ctem_gate_answer as answers

        assert answers.unpaired_gates(rows) == []


@pytest.mark.integration
async def test_a_persons_merge_still_cancels_the_merged_away_work() -> None:
    async with _database() as sessions:
        world = await _world(sessions, threat_case=True)
        async with sessions() as session:
            await store.merge_cases(
                session,
                organization_id=world["org"],
                vertical="cyber",
                target_id=world["threat"],
                source_ids=[world["case"]],
                actor=str(world["user"].id),
                now=NOW,
                actor_kind="user",
            )
            await session.commit()
        async with sessions() as session:
            for name, item_id in world["items"].items():
                item = await session.get(WorkItem, item_id)
                assert item is not None and item.status == "cancelled", name
            survivor = await session.get(CtemCase, world["threat"])
            assert survivor is not None and survivor.state == "new"
            rows = (
                (await session.execute(select(CtemCaseEvent).where(CtemCaseEvent.case_id == world["threat"])))
                .scalars()
                .all()
            )
        from app.services import ctem_gate_answer as answers

        # No gate left naming a cancelled decision.
        assert answers.unpaired_gates(rows) == []


@pytest.mark.integration
async def test_the_repair_restores_a_case_the_old_fold_merged() -> None:
    async with _database() as sessions:
        world = await _world(sessions, threat_case=True)
        async with sessions() as session:
            session.add(
                CtemCaseEvent(
                    case_id=world["case"],
                    actor="system",
                    kind="state",
                    from_value="analyzing",
                    to_value="waiting_decision",
                    at=EARLIER,
                )
            )
            session.add(
                CtemCaseEvent(
                    case_id=world["case"],
                    actor="system",
                    kind="validation",
                    to_value="failed",
                    evidence="openaev:sim-1",
                    at=EARLIER,
                )
            )
            await session.commit()
        # The pre-#5112 fold: a duplicate merge with the #5088 reason (cancels the 4 items and the desk card).
        async with sessions() as session:
            await store.merge_cases(
                session,
                organization_id=world["org"],
                vertical="cyber",
                target_id=world["threat"],
                source_ids=[world["case"]],
                actor="system",
                reason=f"PIR desk case keyed on the OpenCTI report {REPORT}, which holds the threat APT-Y (#5088)",
                now=NOW - timedelta(minutes=5),
            )
            await session.commit()
        async with sessions() as session:
            gate = await session.get(WorkItem, world["items"]["gate"])
            assert gate is not None and gate.status == "cancelled"
        pending = loop.PendingEvents()
        async with sessions() as session:
            out = await repair.repair_fold_merges(session, now=NOW, pending=pending)
            await session.commit()
        assert out["cases"] == 1 and out["items_reopened"] == 5 and out["states_restored"] == 1, out
        assert out["validations_restored"] == 1, out
        async with sessions() as session:
            survivor = await session.get(CtemCase, world["threat"])
            assert survivor is not None and survivor.state == "waiting_decision"
            for name, item_id in world["items"].items():
                item = await session.get(WorkItem, item_id)
                assert item is not None and item.status in ("open", "blocked"), name
                assert str(survivor.id) in item.correlation_key, name
        async with sessions() as session:
            again = await repair.repair_fold_merges(session, now=NOW, pending=loop.PendingEvents())
            await session.commit()
        assert again["items_reopened"] == again["states_restored"] == again["validations_restored"] == 0, again
