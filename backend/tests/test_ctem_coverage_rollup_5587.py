"""OpenCRQ blind spots roll up per cause, never one case per device (#5587).

One evidence-health pass recorded a ``version_unknown`` blind spot per laptop and the gate
opened one "Restore coverage of <host>" case each, while the merged XTM One inventory held
every OS version from another source. The fix: a gap the inventory covers is not recorded,
the gaps of one cause join one case, a pass opens a handful of cases at most, and the sweep
folds the per-device cases already opened into the cause's case (idempotent).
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
from app.services.ctem.cases import case_open, coverage_cases, member_close
from app.services.ctem.scoping import coverage_causes, fix_resolution, pending_events
from app.services.ctem.sources import evidence_health as health
from tests.scratch_database import ALL_TABLES, scratch_database

NOW = datetime(2026, 12, 15, 8, 30, tzinfo=UTC)


def _signal(asset_id: str, *, state: str = "version_unknown", provider: str = "opencrq") -> CtemSignal:
    return CtemSignal(
        id=uuid.uuid4(),
        trigger_path="blind_spot",
        lens="inside",
        source_provider=provider,
        subject_kind="asset",
        subject_ref=f"mac-{asset_id}",
        subject_label=f"mac-{asset_id}: the version is unknown",
        dedupe_key=f"blind_spot:{provider}:asset:{asset_id}:{state}:2026-12-15T08:00:00Z",
        evidence={"state": state, "opencrq_asset_ids": [asset_id], "risk_scenario": "Data theft"},
        state="confirmed",
        decision={"outcome": "case", "state": "confirmed", "severity": "P3", "sla_hours": 720, "scope": {}},
        recorded_via="listener",
        recorded_by="system",
    )


# --- The fix a signal asks for (pure) ------------------------------------------


def test_a_version_unknown_blind_spot_keys_on_its_cause_not_its_device() -> None:
    first, second = fix_resolution.fix_of(_signal("a1")), fix_resolution.fix_of(_signal("a2"))
    assert first.key == second.key == "restore_coverage:cause/opencrq/version_unknown"
    assert first.kind == "restore_coverage"
    assert first.title == "Restore OpenCRQ coverage: OS version unreadable on 1 device"


def test_the_cause_title_counts_the_devices() -> None:
    assert coverage_causes.coverage_cause_title("opencrq", "version_unknown", 293) == (
        "Restore OpenCRQ coverage: OS version unreadable on 293 devices"
    )
    assert (
        coverage_causes.coverage_cause_title("opencrq", "no_source", 2)
        == "Restore OpenCRQ coverage: no source reports on 2 assets"
    )


def test_another_blind_spot_keeps_its_own_fix() -> None:
    other = _signal("a1", state="source_emptied")
    assert coverage_causes.coverage_cause(other) is None
    assert not fix_resolution.fix_of(other).key.startswith(coverage_causes.COVERAGE_CAUSE_PREFIX)


# --- The pass (no database) ---------------------------------------------------


class _Reader:
    tenant, tenant_name = "t1", ""

    def __init__(self, assets: list[dict[str, Any]]):
        self.assets = assets

    async def scenarios(self) -> list[dict[str, Any]]:
        return [{"id": "s-1", "name": "Data theft"}]

    async def evidence_health(self, scenario_id: str, max_age_days: int) -> dict[str, Any]:
        return {"assets": self.assets, "counts": {}, "markingRefs": [], "sources": [], "total": len(self.assets)}


def _asset(asset_id: str, state: str = "version_unknown") -> dict[str, Any]:
    return {
        "supportingAssetId": asset_id,
        "supportingAssetName": f"mac-{asset_id}",
        "markingRefs": [],
        "state": state,
        "lastEvidenceAt": "2026-12-15T08:00:00.000Z",
        "sources": [{"connectorId": None, "origin": "connector", "lastSeenAt": "2026-12-15T08:00:00.000Z"}],
    }


def _patch(monkeypatch: pytest.MonkeyPatch, *, opens: bool) -> dict[str, Any]:
    from app.services.ctem.cases import case_topics, evidence_gap_signals, signal_admission, signal_record

    seen: dict[str, Any] = {"recorded": [], "gated": 0, "covered": set()}

    async def _record(db: Any, **kw: Any) -> tuple[object, bool]:
        seen["recorded"].append(kw["signal"])
        return object(), True

    async def _evaluate(db: Any, row: Any, *, created: bool) -> Any:
        seen["gated"] += 1
        if not opens:
            return None
        events = pending_events.PendingEvents()
        events.add(case_topics.CASE_OPENED, {}, f"e{seen['gated']}")
        return events

    async def _zero(db: Any, **kw: Any) -> int:
        seen["covered"] |= set(kw.get("covered_asset_ids") or ())
        return 0

    monkeypatch.setattr(signal_record, "record_signal", _record)
    monkeypatch.setattr(signal_admission, "evaluate_after_record", _evaluate)
    monkeypatch.setattr(member_close, "close_first_measured", _zero)
    monkeypatch.setattr(member_close, "close_covered", _zero)
    monkeypatch.setattr(coverage_cases, "settle_coverage_members", _zero)
    monkeypatch.setattr(evidence_gap_signals, "free_resolved", _zero)
    monkeypatch.setattr(evidence_gap_signals, "end_gaps", _zero)
    return seen


@pytest.mark.asyncio
async def test_a_version_the_inventory_holds_records_no_blind_spot(monkeypatch: pytest.MonkeyPatch) -> None:
    seen = _patch(monkeypatch, opens=False)
    reader = _Reader([_asset(f"a{i}") for i in range(293)] + [_asset("x1", "no_source")])
    result = await health.run_pass(
        object(),  # type: ignore[arg-type]
        organization_id=uuid.uuid4(),
        reader=reader,
        max_age_days=30,
        now=NOW,
        covered=lambda name, field, _ids: field == "os_version" and name.startswith("mac-a"),
    )
    assert result["counts"]["covered"] == 293
    assert [s.subject_ref for s in seen["recorded"]] == ["mac-x1"]
    assert seen["covered"] == {f"a{i}" for i in range(293)}


@pytest.mark.asyncio
async def test_a_pass_opens_a_handful_of_cases_at_most(monkeypatch: pytest.MonkeyPatch) -> None:
    seen = _patch(monkeypatch, opens=True)
    reader = _Reader([_asset(f"a{i}") for i in range(40)])
    result = await health.run_pass(
        object(),  # type: ignore[arg-type]
        organization_id=uuid.uuid4(),
        reader=reader,
        max_age_days=30,
        now=NOW,
        covered=lambda _name, _field, _ids: False,
    )
    assert seen["gated"] == health.MAX_CASES_PER_PASS
    assert result["counts"]["deferred"] == 40 - health.MAX_CASES_PER_PASS
    assert len(seen["recorded"]) == 40


@pytest.mark.asyncio
async def test_a_pass_cut_by_its_deadline_closes_every_covered_device_on_resume(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen = _patch(monkeypatch, opens=False)
    reader = _Reader([_asset(f"a{i}") for i in range(4)])
    org = uuid.uuid4()
    resume: dict[str, Any] | None = None
    cuts = 0
    while True:
        # A deadline already past: each call handles one gap, then answers its cursor.
        result = await health.run_pass(
            object(),  # type: ignore[arg-type]
            organization_id=org,
            reader=reader,
            max_age_days=30,
            now=NOW,
            deadline=0.0,
            resume=resume,
            covered=lambda _name, field, _ids: field == "os_version",
        )
        if result["complete"]:
            break
        cuts += 1
        assert cuts < 10
        resume = result["cursor"]
    assert cuts >= 3
    assert seen["covered"] == {f"a{i}" for i in range(4)}


# --- On PostgreSQL ---------------------------------------------------------------


@asynccontextmanager
async def _database() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    async with scratch_database("ctemcoverage5587", tables=ALL_TABLES, extensions=("vector",)) as db:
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
    """A case as the burst opened it before #5587: one device, keyed and titled on it."""
    case = CtemCase(
        id=uuid.uuid4(),
        organization_id=org_id,
        vertical="cyber",
        title=f"Restore coverage of {signal.subject_label}",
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
async def test_a_burst_of_blind_spots_opens_one_case_for_the_cause() -> None:
    async with _database() as sessions, sessions() as session:
        org_id = await _org(session)
        signals = [_signal(f"a{i}") for i in range(30)]
        for signal in signals:
            signal.organization_id = org_id
            session.add(signal)
        await session.flush()
        for signal in signals:
            await case_open.open_from_signal(session, signal, events=pending_events.PendingEvents(), now=NOW)
        await session.flush()
        cases = await _open_cases(session, org_id)
        assert len(cases) == 1
        assert cases[0].title == "Restore OpenCRQ coverage: OS version unreadable on 30 devices"


@pytest.mark.integration
@pytest.mark.usefixtures("_quiet")
async def test_the_sweep_folds_the_per_device_burst_and_is_idempotent() -> None:
    async with _database() as sessions, sessions() as session:
        org_id = await _org(session)
        for n in range(21):
            await _per_device_case(session, org_id, _signal(f"a{n}"), n)
        assert len(await _open_cases(session, org_id)) == 21
        merged = await coverage_cases.merge_coverage_cases(session, vertical="cyber", events=None, now=NOW)
        await session.flush()
        cases = await _open_cases(session, org_id)
        assert merged == 20 and len(cases) == 1
        assert cases[0].keys[0] == "restore_coverage:cause/opencrq/version_unknown"
        assert cases[0].title == "Restore OpenCRQ coverage: OS version unreadable on 21 devices"
        assert await coverage_cases.merge_coverage_cases(session, vertical="cyber", events=None, now=NOW) == 0


@pytest.mark.integration
@pytest.mark.usefixtures("_quiet")
async def test_a_burst_already_folded_by_hand_is_kept_and_rekeyed() -> None:
    """The partner folded the per-device cases into one case by hand: the sweep keeps it as the roll-up."""
    async with _database() as sessions, sessions() as session:
        org_id = await _org(session)
        hand = await _per_device_case(session, org_id, _signal("a0"), 0)
        for n in range(1, 18):
            signal = _signal(f"a{n}")
            signal.organization_id = org_id
            signal.state = "case_opened"
            signal.case_id = hand.id
            session.add(signal)
            session.add(CtemCaseIssue(case_id=hand.id, source="signal", external_id=str(signal.id), open=True))
        stray = await _per_device_case(session, org_id, _signal("a99"), 99)
        await session.flush()
        merged = await coverage_cases.merge_coverage_cases(session, vertical="cyber", events=None, now=NOW)
        await session.flush()
        cases = await _open_cases(session, org_id)
        assert merged == 1 and [c.id for c in cases] == [hand.id]
        assert stray.id not in {c.id for c in cases}
        assert cases[0].title == "Restore OpenCRQ coverage: OS version unreadable on 19 devices"
        assert await coverage_cases.merge_coverage_cases(session, vertical="cyber", events=None, now=NOW) == 0


@pytest.mark.integration
@pytest.mark.usefixtures("_quiet")
async def test_devices_the_inventory_covers_close_and_the_last_one_resolves() -> None:
    async with _database() as sessions, sessions() as session:
        org_id = await _org(session)
        for n in range(3):
            await _per_device_case(session, org_id, _signal(f"a{n}"), n)
        await coverage_cases.merge_coverage_cases(session, vertical="cyber", events=None, now=NOW)
        await session.flush()
        closed = await member_close.close_covered(
            session, organization_id=org_id, covered_asset_ids={"a0", "a1"}, now=NOW
        )
        await session.flush()
        cases = await _open_cases(session, org_id)
        assert closed == 2 and cases[0].title == "Restore OpenCRQ coverage: OS version unreadable on 1 device"
        assert await member_close.close_covered(session, organization_id=org_id, covered_asset_ids={"a2"}, now=NOW) == 1
        await session.flush()
        assert await _open_cases(session, org_id) == []
