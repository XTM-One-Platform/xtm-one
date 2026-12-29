"""One injector fault on one asset is one card, whatever number of cases it fails (#5558).

Keyed by injector and case (#5197), one implant that could not start on one asset filed
one fault card per case, and each case's re-run gate was parked behind its own card:
the person faced N fault cards for one fault. The fault is now keyed by injector and
asset; another case it hits joins the open card (``payload.case_ids``) and that case's
``ctem:validation:<case>`` gate parks behind it, silently. Answering ``fixed`` releases
every parked gate. ``integration``: CI's integration job is the one with a PostgreSQL
service.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any

import pytest
from sqlalchemy import select

import app.models  # noqa: F401 - every table, for ALL_TABLES
from app.agents.openaev_detection_desk import EXECUTION_FAILURE_PREFIX
from app.models import decision_hooks
from app.models.user import User
from app.models.work_item import WORK_ITEM_OPEN_STATUSES, WorkItem
from app.services import work_item as wi_service
from app.services.company_managed_writes import person_writer
from app.services.ctem.decisions import execution_failure_cases
from app.services.ctem.validation import execution_failure_link as link
from tests.scratch_database import ALL_TABLES, scratch_database
from tests.work_item_owner import add_owner, owner_of

NOW = datetime(2026, 12, 15, 2, 0, tzinfo=UTC)
WRITER = person_writer(is_admin=False)
INJECTOR = "injector-implant"
ASSET = "asset-laptop-01"
FORMER = f"{EXECUTION_FAILURE_PREFIX}{INJECTOR}"
ASSET_KEY = f"{FORMER}:asset:{ASSET}"
CASES = (
    "5d8f3c2a-1b4e-4a6f-9c7d-2e1f0a9b8c7d",
    "7a1e2b3c-4d5e-4f60-8a9b-0c1d2e3f4a5b",
    "0b2c3d4e-5f60-4a71-8b92-a3b4c5d6e7f8",
    "1c2d3e4f-5a6b-4c7d-8e9f-0a1b2c3d4e5f",
)


# -- pure ------------------------------------------------------------------------------------------


def test_a_fault_naming_its_asset_is_keyed_by_injector_and_asset() -> None:
    payload = {"case_id": CASES[0], "asset_id": ASSET}
    assert link.scoped_key(FORMER, payload) == ASSET_KEY
    assert link.scoped_key(f"{FORMER}:{CASES[0]}", payload) == ASSET_KEY
    assert link.scoped_key(f"{FORMER}:sim-1", {"asset_id": ASSET}) == ASSET_KEY
    # Without an asset, the case scope of #5197 is kept; without either, the key as filed.
    assert link.scoped_key(FORMER, {"case_id": CASES[0]}) == f"{FORMER}:{CASES[0]}"
    assert link.scoped_key(f"{FORMER}:sim-1", {}) == f"{FORMER}:sim-1"
    assert link.scoped_key(ASSET_KEY, {"case_id": CASES[1]}) == ASSET_KEY
    # An asset id that cannot be a key segment is never written into the key.
    assert link.scoped_key(FORMER, {"case_id": CASES[0], "asset_id": "a:b"}) == f"{FORMER}:{CASES[0]}"
    assert link.scoped_key("openaev:detection-desk:gap:x", payload) == "openaev:detection-desk:gap:x"


def test_every_case_and_the_asset_are_read_from_the_item() -> None:
    payload = {"case_id": CASES[0], "ctem_case_id": CASES[0], "case_ids": [CASES[0], CASES[1], "nope"]}
    assert execution_failure_cases.failure_cases(ASSET_KEY, payload) == [CASES[0], CASES[1]]
    assert link.failure_case(ASSET_KEY, payload) == CASES[0]
    assert execution_failure_cases.failure_cases("ctem:validation:x", payload) == []
    assert link.asset_of(ASSET_KEY) == ASSET
    assert link.asset_of(f"{FORMER}:{CASES[0]}", {"asset_id": "other"}) == "other"
    assert link.asset_of(f"{FORMER}:{CASES[0]}") is None
    assert link.injector_of(ASSET_KEY) == INJECTOR


def test_the_former_keys_of_an_asset_fault_stay_readable() -> None:
    assert link.former_keys(ASSET_KEY, {"case_id": CASES[0]}) == [FORMER, f"{FORMER}:{CASES[0]}"]
    assert link.former_keys(ASSET_KEY, {}) == [FORMER]
    assert link.former_keys(f"{FORMER}:{CASES[0]}", {"case_id": CASES[0]}) == [FORMER]
    assert link.former_keys(FORMER, {"case_id": CASES[0]}) == []


def test_the_joined_case_line_names_the_case_and_what_waits() -> None:
    line = link.joined_case_line(CASES[1], ["g1"])
    assert CASES[1] in line and "re-run gate g1 waits on this fault" in line
    assert "next validation waits" in link.joined_case_line(CASES[1], [])


# -- PostgreSQL ------------------------------------------------------------------------------------


@asynccontextmanager
async def _database() -> AsyncIterator[Any]:
    decision_hooks._HAS_TABLE.clear()
    async with scratch_database("faultasset", tables=ALL_TABLES, extensions=("vector",)) as db:
        yield db.sessions


async def _member(sessions: Any) -> User:
    user = User(id=uuid.uuid4(), email=f"f-{uuid.uuid4().hex[:8]}@test.local", full_name="F", hashed_password="x")
    async with sessions() as db:
        db.add(user)
        await db.commit()
    await add_owner(sessions, user.id)
    return user


async def _gate(sessions: Any, user: User, case: str) -> uuid.UUID:
    """The CTEM loop's re-run gate of *case*, waiting for its person."""
    gate = WorkItem(
        id=uuid.uuid4(),
        user_id=user.id,
        title=f"Re-run the validation of case {case}?",
        description="brief",
        payload={"case_id": case},
        status="blocked",
        priority="high",
        correlation_key=f"{link.VALIDATION_GATE_PREFIX}{case}",
        needs_human=True,
        waits_for_user_id=user.id,
        ask={"question": "Re-run?", "options": [{"key": "A", "label": "Yes"}, {"key": "B", "label": "No"}]},
        source="agent",
        last_activity_at=NOW,
    )
    async with sessions() as db:
        db.add(gate)
        await db.commit()
    return gate.id


async def _fault(user: User, case: str, *, key: str = FORMER, asset: str | None = ASSET) -> dict[str, Any]:
    payload: dict[str, Any] = {"case_id": case, "ctem_case_id": case, "simulation_id": f"sim-{case[:4]}"}
    if asset is not None:
        payload["asset_id"] = asset
    return await wi_service.create_work_item(
        user_id=str(user.id),
        title=f"Injector fault on {INJECTOR}",
        description=f"Inject failed on {ASSET} (case {case}): implant could not start.",
        writer=WRITER,
        owner_agent_id=owner_of(user.id),
        correlation_key=f"{key}:{case}",
        payload=payload,
        needs_human=True,
        ask={
            "question": "Repair the implant on this asset?",
            "context": "The implant could not start on the asset.",
            "options": [
                {"key": "route", "label": "Route the repair", "effect": "The owner repairs it."},
                {"key": "fixed", "label": "Fixed", "effect": "The re-run runs."},
                {"key": "accept", "label": "Accept", "effect": "The re-run excludes the injector."},
            ],
            "recommendation": "route",
        },
        dedupe=True,
        dedupe_by="key",
    )


async def _rows(sessions: Any, like: str) -> list[WorkItem]:
    async with sessions() as db:
        rows = await db.execute(
            select(WorkItem).where(WorkItem.correlation_key.like(like), WorkItem.status.in_(WORK_ITEM_OPEN_STATUSES))
        )
        return list(rows.scalars().all())


@pytest.mark.integration
async def test_one_injector_on_one_asset_across_four_cases_is_one_card_and_fixed_releases_four_gates() -> None:
    async with _database() as sessions:
        user = await _member(sessions)
        gates = [await _gate(sessions, user, case) for case in CASES]
        answers = [await _fault(user, case) for case in CASES]
        first = answers[0]
        assert first["correlation_key"] == ASSET_KEY and "deduplicated" not in first
        for later, case in zip(answers[1:], CASES[1:], strict=True):
            assert later["id"] == first["id"] and later["deduplicated"] is True
            assert later["execution_failure_link"]["joined_case_ids"] == [case]

        faults = await _rows(sessions, f"{EXECUTION_FAILURE_PREFIX}%")
        assert [str(f.id) for f in faults] == [first["id"]]
        fault = faults[0]
        assert fault.needs_human is True
        fault_payload = fault.payload or {}
        assert fault_payload[execution_failure_cases.CASE_IDS_KEY] == list(CASES)
        assert fault_payload[link.ASSET_ID_KEY] == ASSET
        assert sorted(fault_payload[link.GATE_IDS_KEY]) == sorted(str(g) for g in gates)
        for case in CASES[1:]:
            assert f"Also fails the validation of case {case}" in (fault.description or "")

        parked = await _rows(sessions, f"{link.VALIDATION_GATE_PREFIX}%")
        assert {g.id for g in parked} == set(gates)
        for gate in parked:
            assert gate.needs_human is None and gate.status == "blocked"
            assert link.is_parked(gate.blocked_reason) and [str(b) for b in gate.blocked_on or []] == [first["id"]]
        # Zero re-run cards visible to the person: the one card left is the fault's.
        async with sessions() as db:
            visible = await db.execute(
                select(WorkItem.id).where(WorkItem.status.in_(WORK_ITEM_OPEN_STATUSES), WorkItem.needs_human.is_(True))
            )
            assert [str(v) for v in visible.scalars()] == [first["id"]]

        async with sessions() as db:
            held = await db.get(WorkItem, uuid.UUID(first["id"]))
            assert held is not None
            released = await link.release_on_answer(db, held, option="fixed", now=NOW)
            await db.commit()
        assert released == len(CASES)
        for gate in await _rows(sessions, f"{link.VALIDATION_GATE_PREFIX}%"):
            assert gate.needs_human is True and not gate.blocked_on and gate.blocked_reason is None


@pytest.mark.integration
async def test_a_gate_filed_after_the_fault_joined_its_case_parks_behind_it() -> None:
    async with _database() as sessions:
        user = await _member(sessions)
        first = await _fault(user, CASES[0])
        joined = await _fault(user, CASES[1])
        assert joined["id"] == first["id"]
        assert joined["execution_failure_link"][link.GATE_IDS_KEY] == []
        gate = await wi_service.create_work_item(
            user_id=str(user.id),
            title=f"Re-run the validation of case {CASES[1]}?",
            writer=WRITER,
            owner_agent_id=owner_of(user.id),
            correlation_key=f"{link.VALIDATION_GATE_PREFIX}{CASES[1]}",
            payload={"case_id": CASES[1]},
        )
        assert gate["payload"][link.FAILURE_IDS_KEY] == [first["id"]]
        async with sessions() as db:
            fault = await db.get(WorkItem, uuid.UUID(first["id"]))
            assert fault is not None and gate["id"] in fault.payload[link.GATE_IDS_KEY]


@pytest.mark.integration
async def test_an_open_fault_of_the_case_key_takes_a_recurrence_of_its_own_case() -> None:
    async with _database() as sessions:
        user = await _member(sessions)
        # The item a deployment filed before #5558: keyed by injector and case, no asset in the payload.
        before = await _fault(user, CASES[0], asset=None)
        assert before["correlation_key"] == f"{FORMER}:{CASES[0]}"
        same = await _fault(user, CASES[0])
        assert same["id"] == before["id"] and same["deduplicated"] is True
        other = await _fault(user, CASES[1])
        assert other["id"] != before["id"] and other["correlation_key"] == ASSET_KEY
