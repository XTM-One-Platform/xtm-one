"""Never-measured control_decay signals roll up into one first-measurement case per group (#3202).

After a purge and resync the evidence health pass recorded one never_measured signal per
supporting asset and each opened its own "Measure <asset> for the first time" case. The
fix keys them on the group (primary asset, else risk scenario): one case per group, the
assets its members, closed asset by asset as OpenCRQ books a first measurement; the
per-asset cases opened before are folded into their group's case by the sweep.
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
from app.services import ctem_case_loop as loop
from app.services import ctem_control_measurement as measurement
from app.services import ctem_evidence_health as health
from tests.scratch_database import ALL_TABLES, scratch_database

NOW = datetime(2026, 11, 30, 12, 0, tzinfo=UTC)


def _signal(
    asset_id: str, *, state: str = "never_measured", scenario: str = "Data theft", primary: str | None = None
) -> CtemSignal:
    sources = [{"from": "primary_asset", "name": primary, "criticality": "high"}] if primary else []
    return CtemSignal(
        id=uuid.uuid4(),
        trigger_path="control_decay",
        lens="inside",
        source_provider="opencrq",
        subject_kind="asset",
        subject_ref=f"host-{asset_id}",
        subject_label=f"host-{asset_id}: reported by a connector but never measured",
        dedupe_key=f"control_decay:opencrq:asset:{asset_id}:{state}:never",
        evidence={"state": state, "opencrq_asset_ids": [asset_id], "risk_scenario": scenario},
        state="confirmed",
        decision={
            "outcome": "case",
            "state": "confirmed",
            "severity": "P3",
            "sla_hours": 720,
            "scope": {"risk_scenarios": [{"id": "rs", "name": scenario}], "sources": sources},
        },
        recorded_via="listener",
        recorded_by="system",
    )


# --- The fix a signal asks for (pure) ------------------------------------------


def test_a_never_measured_signal_keys_on_its_primary_asset_else_its_scenario() -> None:
    by_primary = loop.fix_of(_signal("a1", primary="Customer SaaS"))
    assert by_primary.key == "restore_control:first_measurement/customer saas"
    assert by_primary.title == "Measure 1 asset of Customer SaaS for the first time (no test evidence yet)"
    by_scenario = loop.fix_of(_signal("a2", scenario="Ransomware"))
    assert by_scenario.key == "restore_control:first_measurement/ransomware"
    unscoped = _signal("a3")
    unscoped.evidence = {"state": "never_measured"}
    unscoped.decision = {"outcome": "case", "scope": {}}
    assert loop.fix_of(unscoped).key == "restore_control:first_measurement/unscoped"


@pytest.mark.parametrize(
    "state,key,title",
    [
        ("expired", "restore_control:asset/host-a1", "Re-test the control on host-a1"),
        ("attested_only", "restore_control:asset/host-a1", "Measure the control on host-a1 (attested only)"),
    ],
)
def test_expired_and_attested_only_keep_their_per_asset_case(state: str, key: str, title: str) -> None:
    fix = loop.fix_of(_signal("a1", state=state))
    assert (fix.key, fix.title) == (key, title)


def test_the_roll_up_title_is_still_a_first_measurement_for_the_gate() -> None:
    """#2461: the gate of a never_measured case reads its title tail; the roll-up keeps it."""
    case = CtemCase(trigger_path="control_decay", title=loop.first_measurement_title("Data theft", 42))
    assert case.title == "Measure 42 assets of Data theft for the first time (no test evidence yet)"
    assert measurement.is_never_measured(case) and loop.is_first_measurement_case(case)


def test_the_pass_reads_measured_and_never_measured_assets_by_id() -> None:
    answer = {
        "assets": [
            {"supportingAssetId": "a1", "state": "current"},
            {"supportingAssetId": "a2", "state": "expired"},
            {"supportingAssetId": "a3", "state": "never_measured"},
            {"supportingAssetId": "", "state": "current"},
        ]
    }
    assert health.measured_assets(answer) == ({"a1", "a2"}, {"a3"})


# --- On PostgreSQL ---------------------------------------------------------------


@asynccontextmanager
async def _database() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    async with scratch_database("ctemfirstmeasure", tables=ALL_TABLES, extensions=("vector",)) as db:
        yield db.sessions


@pytest.fixture
def _quiet(monkeypatch: pytest.MonkeyPatch) -> None:
    """No owner lookup, no inventory read, no opening budget: the roll-up is under test."""
    from app.services import ctem_case_opening as case_opening
    from app.services import ctem_case_owner

    async def no_owner(_db: Any, _signal: Any, _case: Any = None) -> ctem_case_owner.Route:
        return ctem_case_owner.Route()

    async def yes(*_a: Any, **_k: Any) -> bool:
        return True

    monkeypatch.setattr(ctem_case_owner, "route_for_signal", no_owner)
    monkeypatch.setattr(case_opening, "is_on", yes)
    monkeypatch.setattr(case_opening, "take_opening_token", yes)


async def _org(session: AsyncSession) -> uuid.UUID:
    org = Organization(id=uuid.uuid4(), name="Org", role="primary")
    session.add(org)
    await session.flush()
    return org.id


async def _open_all(session: AsyncSession, org_id: uuid.UUID, signals: list[CtemSignal]) -> None:
    for signal in signals:
        signal.organization_id = org_id
        session.add(signal)
    await session.flush()
    for signal in signals:
        await loop.open_from_signal(session, signal, events=loop.PendingEvents(), now=NOW)
    await session.flush()


async def _open_cases(session: AsyncSession, org_id: uuid.UUID) -> list[CtemCase]:
    rows = await session.execute(
        select(CtemCase).where(CtemCase.organization_id == org_id, CtemCase.state.in_(OPEN_STATES))
    )
    return list(rows.scalars())


@pytest.mark.integration
@pytest.mark.usefixtures("_quiet")
async def test_hundreds_of_never_measured_assets_open_one_case_per_group() -> None:
    async with _database() as sessions, sessions() as session:
        org_id = await _org(session)
        groups = [f"Scenario {g}" for g in range(4)]
        signals = [_signal(f"a{i}", scenario=groups[i % 4]) for i in range(120)]
        await _open_all(session, org_id, signals)
        cases = await _open_cases(session, org_id)
        assert len(cases) == 4
        assert sorted(c.title for c in cases) == [
            f"Measure 30 assets of {g} for the first time (no test evidence yet)" for g in groups
        ]
        # A second identical pass records nothing new: the signals are already on their case.
        for signal in signals:
            assert await loop.open_from_signal(session, signal, now=NOW) is None
        assert len(await _open_cases(session, org_id)) == 4


@pytest.mark.integration
@pytest.mark.usefixtures("_quiet")
async def test_a_first_measurement_closes_its_member_and_the_last_one_resolves_the_case() -> None:
    async with _database() as sessions, sessions() as session:
        org_id = await _org(session)
        signals = [_signal(f"a{i}") for i in range(3)]
        await _open_all(session, org_id, signals)
        (case,) = await _open_cases(session, org_id)
        closed = await loop.close_first_measured(session, organization_id=org_id, measured_asset_ids={"a0"}, now=NOW)
        assert closed == 1
        assert case.title == "Measure 2 assets of Data theft for the first time (no test evidence yet)"
        assert case.state in OPEN_STATES
        # The same pass again changes nothing; an asset still never measured is never closed.
        assert await loop.close_first_measured(session, organization_id=org_id, measured_asset_ids={"a0"}) == 0
        closed = await loop.close_first_measured(
            session, organization_id=org_id, measured_asset_ids={"a1", "a2"}, now=NOW
        )
        assert closed == 2
        await session.flush()
        await session.refresh(case)
        assert case.state == "resolved" and case.resolution_kind == "fixed"
        assert case.validations[-1]["kind"] == loop.FIRST_MEASUREMENT_KIND


@pytest.mark.integration
@pytest.mark.usefixtures("_quiet")
async def test_per_asset_first_measurement_cases_fold_into_their_group_once() -> None:
    async with _database() as sessions, sessions() as session:
        org_id = await _org(session)
        signals = [_signal(f"a{i}", scenario="Data theft" if i < 3 else "Ransomware") for i in range(5)]
        for n, signal in enumerate(signals):
            signal.organization_id = org_id
            signal.state = "case_opened"
            # The cases opened before #3202: one per asset, keyed and titled on it.
            case = CtemCase(
                id=uuid.uuid4(),
                organization_id=org_id,
                vertical="cyber",
                title=f"Measure {signal.subject_ref} for the first time (no test evidence yet)",
                remediation_kind="restore_control",
                keys=[f"restore_control:asset/{signal.subject_ref}"],
                pinned_issues=[],
                state="new",
                state_since=NOW,
                trigger_path="control_decay",
                risk_scenario_ids=[],
                severity="P3",
                sla_due_at=NOW + timedelta(days=30),
                tickets=[],
                validations=[],
                validation_plan=False,
                created_at=NOW + timedelta(minutes=n),
            )
            session.add(case)
            await session.flush()
            signal.case_id = case.id
            session.add(signal)
            session.add(CtemCaseIssue(case_id=case.id, source="signal", external_id=str(signal.id), open=True))
        # An expired per-asset case is a real control to restore: never folded.
        expired = CtemCase(
            id=uuid.uuid4(),
            organization_id=org_id,
            vertical="cyber",
            title="Re-test the control on host-z",
            remediation_kind="restore_control",
            keys=["restore_control:asset/host-z"],
            pinned_issues=[],
            state="new",
            state_since=NOW,
            trigger_path="control_decay",
            risk_scenario_ids=[],
            tickets=[],
            validations=[],
            validation_plan=False,
            created_at=NOW,
        )
        session.add(expired)
        await session.flush()
        merged = await loop.merge_first_measurement_cases(session, vertical="cyber", events=None, now=NOW)
        await session.flush()
        assert merged == 3  # five cases, two groups: three folded into the two survivors
        cases = {c.title: c for c in await _open_cases(session, org_id)}
        assert set(cases) == {
            "Measure 3 assets of Data theft for the first time (no test evidence yet)",
            "Measure 2 assets of Ransomware for the first time (no test evidence yet)",
            "Re-test the control on host-z",
        }
        theft = cases["Measure 3 assets of Data theft for the first time (no test evidence yet)"]
        assert theft.keys == ["restore_control:first_measurement/data theft"]
        # A re-run changes nothing; a new never-measured signal of the group joins the roll-up.
        assert await loop.merge_first_measurement_cases(session, vertical="cyber", events=None, now=NOW) == 0
        late = _signal("a9", scenario="Data theft")
        await _open_all(session, org_id, [late])
        assert late.case_id == theft.id
        assert theft.title == "Measure 4 assets of Data theft for the first time (no test evidence yet)"


@pytest.mark.integration
@pytest.mark.usefixtures("_quiet")
async def test_the_fold_takes_the_roll_up_of_the_same_organization_only() -> None:
    """Review of #3206: a group key is the same in every organization; the survivor is never another one's."""
    async with _database() as sessions, sessions() as session:
        org_a = await _org(session)
        tracked = Organization(id=uuid.uuid4(), name="Subsidiary", role="tracked", relationship="subsidiary")
        session.add(tracked)
        await session.flush()
        org_b = tracked.id
        # Organization A already has its roll-up case for the group.
        await _open_all(session, org_a, [_signal("x1")])
        (roll_up_a,) = await _open_cases(session, org_a)
        # Organization B has the per-asset cases opened before #3202, same group.
        for n, signal in enumerate([_signal(f"b{i}") for i in range(2)]):
            signal.organization_id = org_b
            signal.state = "case_opened"
            case = CtemCase(
                id=uuid.uuid4(),
                organization_id=org_b,
                vertical="cyber",
                title=f"Measure {signal.subject_ref} for the first time (no test evidence yet)",
                remediation_kind="restore_control",
                keys=[f"restore_control:asset/{signal.subject_ref}"],
                pinned_issues=[],
                state="new",
                state_since=NOW,
                trigger_path="control_decay",
                risk_scenario_ids=[],
                severity="P3",
                sla_due_at=NOW + timedelta(days=30),
                tickets=[],
                validations=[],
                validation_plan=False,
                created_at=NOW + timedelta(minutes=n),
            )
            session.add(case)
            await session.flush()
            signal.case_id = case.id
            session.add(signal)
            session.add(CtemCaseIssue(case_id=case.id, source="signal", external_id=str(signal.id), open=True))
        await session.flush()
        assert await loop.merge_first_measurement_cases(session, vertical="cyber", events=None, now=NOW) == 1
        await session.flush()
        (roll_up_b,) = await _open_cases(session, org_b)
        assert roll_up_b.id != roll_up_a.id
        assert roll_up_b.keys == ["restore_control:first_measurement/data theft"]
        assert roll_up_b.title == "Measure 2 assets of Data theft for the first time (no test evidence yet)"
        assert [c.id for c in await _open_cases(session, org_a)] == [roll_up_a.id]
