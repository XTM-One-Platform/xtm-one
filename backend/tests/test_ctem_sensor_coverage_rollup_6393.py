"""Sensor-coverage blind spots roll up per cause, never one case per device (#6393).

The daily inventory evaluation recorded one ``no_sensor`` or ``sensor_silent`` blind spot per
device (``ctem_sensor_coverage``), keyed ``blind_spot:xtm_one:<cause>:asset:<id>`` with the cause
in ``evidence.detail``. The roll-up of #5587 read the cause from ``evidence.state`` only, so each
finding opened its own "Restore coverage of <host>" case. The fix: the sensor causes roll up like
``version_unknown``, a device joins the open cause case, and the sweep folds the per-device cases
already opened.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

import app.models  # noqa: F401 - registers every mapper on Base.metadata
from app.models.ctem_case import OPEN_STATES, CtemCase, CtemCaseIssue
from app.models.ctem_signal import CtemSignal
from app.models.organization import Organization
from app.services.ctem.cases import case_open, coverage_cases
from app.services.ctem.scoping import coverage_causes, fix_resolution, pending_events
from tests.scratch_database import ALL_TABLES, scratch_database

NOW = datetime(2026, 12, 21, 8, 11, tzinfo=UTC)


def _signal(asset_id: str, *, detail: str = "no_sensor") -> CtemSignal:
    """A blind spot as ``sensor_pass.evaluate`` records it."""
    return CtemSignal(
        id=uuid.uuid4(),
        trigger_path="blind_spot",
        lens="inside",
        source_provider="xtm_one",
        subject_kind="asset",
        subject_ref=f"host-{asset_id}",
        subject_label=f"host-{asset_id}: no EDR sensor reports this device",
        dedupe_key=f"blind_spot:xtm_one:{detail}:asset:{asset_id}",
        evidence={
            "event": "sensor_coverage_gap",
            "detail": detail,
            "record_id": str(uuid.uuid4()),
            "source": "intune",
            "assets": [f"host-{asset_id}"],
        },
        state="confirmed",
        decision={"outcome": "case", "state": "confirmed", "severity": "P3", "sla_hours": 720, "scope": {}},
        recorded_via="listener",
        recorded_by="system",
    )


# --- The fix a signal asks for (pure) ------------------------------------------


@pytest.mark.parametrize("detail", ["no_sensor", "sensor_silent"])
def test_a_sensor_blind_spot_keys_on_its_cause_not_its_device(detail: str) -> None:
    first, second = (
        fix_resolution.fix_of(_signal("a1", detail=detail)),
        fix_resolution.fix_of(_signal("a2", detail=detail)),
    )
    assert first.key == second.key == f"restore_coverage:cause/xtm_one/{detail}"
    assert first.kind == "restore_coverage"
    assert coverage_causes.coverage_cause(_signal("a1", detail=detail)) == ("xtm_one", detail)


def test_the_two_sensor_causes_are_two_cases() -> None:
    assert fix_resolution.fix_of(_signal("a1")).key != fix_resolution.fix_of(_signal("a1", detail="sensor_silent")).key


def test_the_sensor_cause_title_counts_the_devices() -> None:
    assert coverage_causes.coverage_cause_title("xtm_one", "no_sensor", 368) == (
        "Restore EDR coverage: no sensor reports on 368 devices"
    )
    assert coverage_causes.coverage_cause_title("xtm_one", "sensor_silent", 1) == (
        "Restore EDR coverage: sensor silent on 1 device"
    )


def test_a_detail_outside_the_sensor_event_is_not_a_cause() -> None:
    other = _signal("a1")
    other.evidence = {"detail": "no_sensor"}
    assert coverage_causes.coverage_cause(other) is None


# --- Opening and folding (Postgres) ----------------------------------------------


@asynccontextmanager
async def _database() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    async with scratch_database("ctemsensor6393", tables=ALL_TABLES, extensions=("vector",)) as db:
        yield db.sessions


@pytest.fixture
def _quiet(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services.ctem.cases import case_owner as ctem_case_owner
    from app.services.ctem.cases import opening_budget
    from app.services.ctem.scoping import opening_pause

    async def no_owner(_db: Any, _signal: Any, _case: Any = None) -> ctem_case_owner.Route:
        return ctem_case_owner.Route()

    async def yes(*_a: Any, **_k: Any) -> bool:
        return True

    monkeypatch.setattr(ctem_case_owner, "route_for_signal", no_owner)
    monkeypatch.setattr(opening_pause, "is_on", yes)
    monkeypatch.setattr(opening_budget, "take_opening_token", yes)


async def _org(session: AsyncSession) -> uuid.UUID:
    org = Organization(id=uuid.uuid4(), name="Org", role="primary")
    session.add(org)
    await session.flush()
    return org.id


async def _open_cases(session: AsyncSession, org_id: uuid.UUID) -> list[CtemCase]:
    rows = await session.execute(
        select(CtemCase).where(CtemCase.organization_id == org_id, CtemCase.state.in_(OPEN_STATES))
    )
    return list(rows.scalars())


async def _per_device_case(session: AsyncSession, org_id: uuid.UUID, signal: CtemSignal, n: int) -> CtemCase:
    """A case as the 21 Dec 2026 burst opened it: one device, keyed and titled on it."""
    case = CtemCase(
        id=uuid.uuid4(),
        organization_id=org_id,
        vertical="cyber",
        title=f"Restore coverage of {signal.subject_ref}",
        remediation_kind="restore_coverage",
        keys=[f"restore_coverage:asset/{signal.subject_ref}"],
        pinned_issues=[],
        state="new",
        state_since=NOW,
        trigger_path="blind_spot",
        risk_scenario_ids=[],
        severity="P3",
        sla_due_at=NOW + timedelta(days=30),
        tickets=[],
        validations=[],
        validation_plan=False,
        created_at=NOW + timedelta(seconds=n),
    )
    session.add(case)
    await session.flush()
    signal.organization_id = org_id
    signal.state = "case_opened"
    signal.case_id = case.id
    session.add(signal)
    session.add(CtemCaseIssue(case_id=case.id, source="signal", external_id=str(signal.id), open=True))
    await session.flush()
    return case


@pytest.mark.integration
@pytest.mark.usefixtures("_quiet")
async def test_a_pass_over_many_sensorless_devices_opens_one_case_per_cause() -> None:
    async with _database() as sessions, sessions() as session:
        org_id = await _org(session)
        signals = [_signal(f"a{i}") for i in range(25)] + [_signal(f"s{i}", detail="sensor_silent") for i in range(7)]
        for signal in signals:
            signal.organization_id = org_id
            session.add(signal)
        await session.flush()
        for signal in signals:
            await case_open.open_from_signal(session, signal, events=pending_events.PendingEvents(), now=NOW)
        await session.flush()
        titles = sorted(c.title for c in await _open_cases(session, org_id))
        assert titles == [
            "Restore EDR coverage: no sensor reports on 25 devices",
            "Restore EDR coverage: sensor silent on 7 devices",
        ]


@pytest.mark.integration
@pytest.mark.usefixtures("_quiet")
async def test_a_device_under_the_open_cause_case_joins_it() -> None:
    async with _database() as sessions, sessions() as session:
        org_id = await _org(session)
        first = _signal("a0")
        first.organization_id = org_id
        session.add(first)
        await session.flush()
        await case_open.open_from_signal(session, first, events=pending_events.PendingEvents(), now=NOW)
        await session.flush()
        later = _signal("a1")
        later.organization_id = org_id
        session.add(later)
        await session.flush()
        await case_open.open_from_signal(
            session, later, events=pending_events.PendingEvents(), now=NOW + timedelta(days=1)
        )
        await session.flush()
        cases = await _open_cases(session, org_id)
        assert len(cases) == 1 and later.case_id == first.case_id == cases[0].id
        assert cases[0].title == "Restore EDR coverage: no sensor reports on 2 devices"


@pytest.mark.integration
@pytest.mark.usefixtures("_quiet")
async def test_the_sweep_folds_the_per_device_sensor_cases_per_cause() -> None:
    async with _database() as sessions, sessions() as session:
        org_id = await _org(session)
        for n in range(12):
            await _per_device_case(session, org_id, _signal(f"a{n}"), n)
        for n in range(5):
            await _per_device_case(session, org_id, _signal(f"s{n}", detail="sensor_silent"), 100 + n)
        assert len(await _open_cases(session, org_id)) == 17
        merged = await coverage_cases.merge_coverage_cases(session, vertical="cyber", events=None, now=NOW)
        await session.flush()
        cases = await _open_cases(session, org_id)
        assert merged == 15 and len(cases) == 2
        assert sorted(c.keys[0] for c in cases) == [
            "restore_coverage:cause/xtm_one/no_sensor",
            "restore_coverage:cause/xtm_one/sensor_silent",
        ]
        assert sorted(c.title for c in cases) == [
            "Restore EDR coverage: no sensor reports on 12 devices",
            "Restore EDR coverage: sensor silent on 5 devices",
        ]
        assert await coverage_cases.merge_coverage_cases(session, vertical="cyber", events=None, now=NOW) == 0


@pytest.mark.integration
async def test_a_closed_sensor_cause_sets_its_waiting_blind_spots_aside() -> None:
    async with _database() as sessions, sessions() as session:
        org_id = await _org(session)
        waiting = [_signal(f"a{i}") for i in range(3)] + [_signal("s0", detail="sensor_silent")]
        for signal in waiting:
            signal.organization_id = org_id
            session.add(signal)
        await session.flush()
        settled = await coverage_cases.settle_waiting_coverage(
            session, organization_id=org_id, provider="xtm_one", state="no_sensor", reason="test", now=NOW
        )
        await session.flush()
        assert settled == 3
        assert [s.state for s in waiting] == ["discarded", "discarded", "discarded", "confirmed"]
