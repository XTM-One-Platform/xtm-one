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
from app.services.ctem.cases import case_open, first_measurement, first_measurement_merge, member_close
from app.services.ctem.scoping import control_signals, fix_resolution, pending_events
from app.services.ctem.sources import evidence_health as health
from app.services.ctem.validation import control_measurement as measurement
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


def _without_scenario(signal: CtemSignal) -> CtemSignal:
    """*signal* with no risk scenario in its evidence or scope, its primary asset sources kept."""
    decision = dict(signal.decision or {})
    scope = dict(decision.get("scope") or {})
    decision["scope"] = {"sources": scope.get("sources") or []}
    signal.decision = decision
    signal.evidence = {"state": "never_measured"}
    return signal


# --- The fix a signal asks for (pure) ------------------------------------------


def test_a_never_measured_signal_keys_on_its_scenario_else_its_primary_asset() -> None:
    """#3202 reopened: the scenario groups first; a primary asset only when no scenario is named."""
    by_scenario = fix_resolution.fix_of(_signal("a1", scenario="Ransomware", primary="Customer SaaS"))
    assert by_scenario.key == "restore_control:first_measurement/ransomware"
    assert by_scenario.title == "Measure 1 asset of Ransomware for the first time (no test evidence yet)"
    assert (
        fix_resolution.fix_of(_without_scenario(_signal("a2", primary="Customer SaaS"))).key
        == "restore_control:first_measurement/customer saas"
    )
    unscoped = _signal("a3")
    unscoped.evidence = {"state": "never_measured"}
    unscoped.decision = {"outcome": "case", "scope": {}}
    assert fix_resolution.fix_of(unscoped).key == "restore_control:first_measurement/unscoped"


def test_an_asset_that_is_its_own_primary_asset_never_makes_a_group_of_one() -> None:
    """#3202 reopened: a repository or workflow registered as its own primary asset grouped alone."""
    signal = _without_scenario(_signal("a1", primary="host-a1"))
    assert fix_resolution.fix_of(signal).key == "restore_control:first_measurement/unscoped"


@pytest.mark.parametrize(
    "state,key,title",
    [
        # #5584: expired and attested-only evidence roll up per risk scenario and state, never per asset.
        ("expired", "restore_control:scenario/expired/data theft", "Re-test the controls of Data theft"),
        (
            "attested_only",
            "restore_control:scenario/attested_only/data theft",
            "Measure the attested controls of Data theft",
        ),
    ],
)
def test_expired_and_attested_only_roll_up_per_scenario(state: str, key: str, title: str) -> None:
    fix = fix_resolution.fix_of(_signal("a1", state=state))
    assert (fix.key, fix.title) == (key, title)


def test_the_roll_up_title_is_still_a_first_measurement_for_the_gate() -> None:
    """#2461: the gate of a never_measured case reads its title tail; the roll-up keeps it."""
    case = CtemCase(trigger_path="control_decay", title=control_signals.first_measurement_title("Data theft", 42))
    assert case.title == "Measure 42 assets of Data theft for the first time (no test evidence yet)"
    assert measurement.is_never_measured(case) and first_measurement.is_first_measurement_case(case)


def test_the_pass_reads_measured_and_never_measured_assets_by_id() -> None:
    answer = {
        "assets": [
            {"supportingAssetId": "a1", "state": "current"},
            {"supportingAssetId": "a2", "state": "expired"},
            {"supportingAssetId": "a3", "state": "never_measured"},
            {"supportingAssetId": "", "state": "current"},
        ]
    }
    assert health.measured_assets(health.asset_states(answer)) == ({"a1", "a2"}, {"a3"})


# --- On PostgreSQL ---------------------------------------------------------------


@asynccontextmanager
async def _database() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    async with scratch_database("ctemfirstmeasure", tables=ALL_TABLES, extensions=("vector",)) as db:
        yield db.sessions


@pytest.fixture
def _quiet(monkeypatch: pytest.MonkeyPatch) -> None:
    """No owner lookup, no inventory read, no opening budget: the roll-up is under test."""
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


async def _open_all(session: AsyncSession, org_id: uuid.UUID, signals: list[CtemSignal]) -> None:
    for signal in signals:
        signal.organization_id = org_id
        session.add(signal)
    await session.flush()
    for signal in signals:
        await case_open.open_from_signal(session, signal, events=pending_events.PendingEvents(), now=NOW)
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
            assert await case_open.open_from_signal(session, signal, now=NOW) is None
        assert len(await _open_cases(session, org_id)) == 4


#: The fixture of the PR body (#3202 reopened): 500 never-measured assets, each its own primary
#: asset (no shared group), spread over three risk scenarios.
UNGROUPED_ASSETS = 500
UNGROUPED_SCENARIOS = ("Product source code and release pipeline", "Customer SaaS", "Data theft")


def _ungrouped(n: int) -> CtemSignal:
    return _signal(f"a{n}", scenario=UNGROUPED_SCENARIOS[n % 3], primary=f"host-a{n}")


@pytest.mark.integration
@pytest.mark.usefixtures("_quiet")
async def test_five_hundred_ungrouped_assets_open_one_case_per_scenario() -> None:
    async with _database() as sessions, sessions() as session:
        org_id = await _org(session)
        await _open_all(session, org_id, [_ungrouped(n) for n in range(UNGROUPED_ASSETS)])
        cases = await _open_cases(session, org_id)
        # Before the fix: 500 cases, one per asset (its own primary asset named the group).
        assert len(cases) == len(UNGROUPED_SCENARIOS)
        assert sum(int(c.title.split()[1]) for c in cases) == UNGROUPED_ASSETS


@pytest.mark.integration
@pytest.mark.usefixtures("_quiet")
async def test_the_groups_of_one_already_open_fold_into_their_scenario_case() -> None:
    """#3202 reopened: the repair folds the untouched roll-ups of one asset; a triaged one stays."""
    async with _database() as sessions, sessions() as session:
        org_id = await _org(session)
        signals = [_ungrouped(n) for n in range(UNGROUPED_ASSETS)]
        for n, signal in enumerate(signals):
            signal.organization_id = org_id
            signal.state = "case_opened"
            # The cases #3206 opened: a roll-up of one, keyed and titled on the asset itself.
            case = CtemCase(
                id=uuid.uuid4(),
                organization_id=org_id,
                vertical="cyber",
                title=control_signals.first_measurement_title(signal.subject_ref, 1),
                remediation_kind="restore_control",
                keys=[control_signals.first_measurement_key(signal.subject_ref)],
                pinned_issues=[],
                state="analyzing" if n == 0 else "new",
                state_since=NOW,
                trigger_path="control_decay",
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
            signal.case_id = case.id
            session.add(signal)
            session.add(CtemCaseIssue(case_id=case.id, source="signal", external_id=str(signal.id), open=True))
        await session.flush()
        assert len(await _open_cases(session, org_id)) == UNGROUPED_ASSETS
        merged = await first_measurement_merge.merge_first_measurement_cases(
            session, vertical="cyber", events=None, now=NOW
        )
        await session.flush()
        cases = await _open_cases(session, org_id)
        # After: one case per scenario, plus the one a person triaged (kept as it is).
        assert merged == UNGROUPED_ASSETS - 1 - len(UNGROUPED_SCENARIOS)
        assert len(cases) == len(UNGROUPED_SCENARIOS) + 1
        keys = sorted(k for c in cases for k in c.keys if c.state == "new")
        assert keys == sorted(control_signals.first_measurement_key(s) for s in UNGROUPED_SCENARIOS)
        assert (
            await first_measurement_merge.merge_first_measurement_cases(session, vertical="cyber", events=None, now=NOW)
            == 0
        )


@pytest.mark.integration
@pytest.mark.usefixtures("_quiet")
async def test_a_first_measurement_closes_its_member_and_the_last_one_resolves_the_case() -> None:
    async with _database() as sessions, sessions() as session:
        org_id = await _org(session)
        signals = [_signal(f"a{i}") for i in range(3)]
        await _open_all(session, org_id, signals)
        (case,) = await _open_cases(session, org_id)
        closed = await member_close.close_first_measured(
            session, organization_id=org_id, measured_asset_ids={"a0"}, now=NOW
        )
        assert closed == 1
        assert case.title == "Measure 2 assets of Data theft for the first time (no test evidence yet)"
        assert case.state in OPEN_STATES
        # The same pass again changes nothing; an asset still never measured is never closed.
        assert await member_close.close_first_measured(session, organization_id=org_id, measured_asset_ids={"a0"}) == 0
        closed = await member_close.close_first_measured(
            session, organization_id=org_id, measured_asset_ids={"a1", "a2"}, now=NOW
        )
        assert closed == 2
        await session.flush()
        await session.refresh(case)
        assert case.state == "resolved" and case.resolution_kind == "fixed"
        assert case.validations[-1]["kind"] == first_measurement.FIRST_MEASUREMENT_KIND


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
        merged = await first_measurement_merge.merge_first_measurement_cases(
            session, vertical="cyber", events=None, now=NOW
        )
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
        assert (
            await first_measurement_merge.merge_first_measurement_cases(session, vertical="cyber", events=None, now=NOW)
            == 0
        )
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
        assert (
            await first_measurement_merge.merge_first_measurement_cases(session, vertical="cyber", events=None, now=NOW)
            == 1
        )
        await session.flush()
        (roll_up_b,) = await _open_cases(session, org_b)
        assert roll_up_b.id != roll_up_a.id
        assert roll_up_b.keys == ["restore_control:first_measurement/data theft"]
        assert roll_up_b.title == "Measure 2 assets of Data theft for the first time (no test evidence yet)"
        assert [c.id for c in await _open_cases(session, org_a)] == [roll_up_a.id]
