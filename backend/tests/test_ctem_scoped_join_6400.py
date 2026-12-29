"""A coverage gap joins the open control or coverage case of its scope (#6400).

A blind spot on a server of one primary asset opened a case of its own while an open
``restore_control`` case of the same primary asset already worked it; the Loop merged the two
at about 1.29M input tokens. The fix: a ``blind_spot`` or ``control_decay`` signal whose primary
asset or asset group an open ``restore_control`` or ``restore_coverage`` case holds joins it, no
case opens and no ``ctem_case.opened`` event is raised. #6828: only a signal keyed on its device
alone does; one whose key names a cause or a control goes to the case of that fix.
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
from app.services.ctem.cases import case_open, case_topics
from app.services.ctem.scoping import coverage_causes, pending_events
from app.services.ctem.scoping import scoped_join as scoped
from tests.scratch_database import ALL_TABLES, scratch_database

NOW = datetime(2026, 12, 21, 9, 0, tzinfo=UTC)
PRIMARY = "Customer SaaS platform"


def _decision(primary: str | None) -> dict[str, Any]:
    sources = [{"from": "primary_asset", "name": primary, "criticality": "high", "basis": "proven"}] if primary else []
    return {"outcome": "case", "state": "confirmed", "severity": "P3", "sla_hours": 720, "scope": {"sources": sources}}


def _blind_spot(host: str, *, primary: str | None = PRIMARY, state: str = "agent_silent") -> CtemSignal:
    return CtemSignal(
        id=uuid.uuid4(),
        trigger_path="blind_spot",
        lens="inside",
        source_provider="defender",
        subject_kind="asset",
        subject_ref=host,
        subject_label=host,
        dedupe_key=f"blind_spot:defender:asset:{host}:{state}",
        evidence={"state": state},
        state="confirmed",
        decision=_decision(primary),
        recorded_via="listener",
        recorded_by="system",
    )


def _control_signal(host: str, *, primary: str | None = PRIMARY) -> CtemSignal:
    signal = _blind_spot(host, primary=primary)
    signal.trigger_path = "control_decay"
    signal.dedupe_key = f"control_decay:openaev:asset:{host}"
    signal.evidence = {"state": "regressed", "control": "EDR tamper protection"}
    return signal


# --- The pick (pure) ---------------------------------------------------------------


def test_a_shared_primary_asset_wins_over_a_shared_group() -> None:
    mine = scoped.Scope(frozenset({"customer saas platform"}), frozenset({"g1"}))
    by_group = ("case-group", scoped.Scope(frozenset(), frozenset({"g1"})))
    by_primary = ("case-primary", scoped.Scope(frozenset({"customer saas platform"}), frozenset()))
    match = scoped.pick_scoped_case(mine, [by_group, by_primary], {"g1": "Staging workers"})
    assert match == scoped.ScopedMatch("case-primary", "primary_asset", "customer saas platform")


def test_a_shared_group_joins_and_names_the_group() -> None:
    mine = scoped.Scope(frozenset(), frozenset({"g1"}))
    match = scoped.pick_scoped_case(
        mine, [("c", scoped.Scope(frozenset(), frozenset({"g1", "g2"})))], {"g1": "Workers"}
    )
    assert match == scoped.ScopedMatch("c", "asset_group", "Workers")


def test_nothing_shared_joins_nothing() -> None:
    mine = scoped.Scope(frozenset({"billing"}), frozenset({"g9"}))
    assert scoped.pick_scoped_case(mine, [("c", scoped.Scope(frozenset({"crm"}), frozenset({"g1"})))]) is None


def test_roll_ups_and_other_kinds_are_never_a_target() -> None:
    assert scoped.is_scoped_target(CtemCase(remediation_kind="restore_control", keys=["restore_control:control/edr"]))
    assert scoped.is_scoped_target(CtemCase(remediation_kind="restore_coverage", keys=["restore_coverage:asset/h1"]))
    assert not scoped.is_scoped_target(
        CtemCase(remediation_kind="restore_coverage", keys=["restore_coverage:cause/xtm_one/no_sensor"])
    )
    assert not scoped.is_scoped_target(
        CtemCase(remediation_kind="restore_control", keys=["restore_control:first_measurement/billing"])
    )
    assert not scoped.is_scoped_target(CtemCase(remediation_kind="patch", keys=["patch:vulnerability/cve-2026-1"]))


def test_only_coverage_gaps_take_the_scoped_join() -> None:
    unnamed = _control_signal("h1")
    unnamed.evidence = {"state": "expired"}
    assert scoped.scoped_path(_blind_spot("h1")) and scoped.scoped_path(unnamed)
    assert not scoped.scoped_path(_control_signal("h1")), "#6828: its key names a control"
    assert not scoped.scoped_path(_coverage_finding("h1", "merge_candidate")), "#6828: its key names a cause"
    other = _blind_spot("h1")
    other.trigger_path = "new_vulnerability"
    assert not scoped.scoped_path(other)


# --- On PostgreSQL ---------------------------------------------------------------


@asynccontextmanager
async def _database() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    async with scratch_database("ctemscopedjoin6400", tables=ALL_TABLES, extensions=("vector",)) as db:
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


async def _control_case(
    session: AsyncSession, org_id: uuid.UUID, member: CtemSignal, *, state: str = "new"
) -> CtemCase:
    """An open ``restore_control`` case holding *member*, as the gate opened it."""
    case = CtemCase(
        id=uuid.uuid4(),
        organization_id=org_id,
        vertical="cyber",
        title="Restore EDR tamper protection",
        remediation_kind="restore_control",
        keys=["restore_control:control/edr-tamper-protection"],
        pinned_issues=[],
        state=state,
        state_since=NOW,
        trigger_path="control_decay",
        risk_scenario_ids=[],
        severity="P3",
        sla_due_at=NOW + timedelta(days=30),
        tickets=[],
        validations=[],
        validation_plan=False,
        created_at=NOW - timedelta(days=1),
    )
    session.add(case)
    await session.flush()
    member.organization_id = org_id
    member.state = "case_opened"
    member.case_id = case.id
    session.add(member)
    session.add(CtemCaseIssue(case_id=case.id, source="signal", external_id=str(member.id), open=True))
    await session.flush()
    return case


def _joined(signal: CtemSignal) -> dict[str, Any] | None:
    """The ``joined_case`` record the scoped join wrote on *signal*'s decision, ``None`` when none."""
    decision = signal.decision or {}
    joined = decision.get("joined_case")
    return joined if isinstance(joined, dict) else None


async def _cases(session: AsyncSession, org_id: uuid.UUID) -> list[CtemCase]:
    rows = await session.execute(
        select(CtemCase).where(CtemCase.organization_id == org_id, CtemCase.state.in_(OPEN_STATES))
    )
    return list(rows.scalars())


async def _group(session: AsyncSession, org_id: uuid.UUID, name: str, hosts: list[str]) -> None:
    from app.models.organization_asset import OrganizationAsset
    from app.models.organization_asset_record import (
        OrganizationAssetGroup,
        OrganizationAssetGroupMember,
        OrganizationAssetRecord,
    )

    group = OrganizationAssetGroup(
        id=uuid.uuid4(), organization_id=org_id, source="manual", external_id=name, name=name, name_key=name.lower()
    )
    session.add(group)
    for host in hosts:
        asset = OrganizationAsset(
            id=uuid.uuid4(), organization_id=org_id, canonical_key=f"name:{host}", name=host, name_key=host.lower()
        )
        session.add(asset)
        await session.flush()
        record = OrganizationAssetRecord(
            id=uuid.uuid4(),
            organization_id=org_id,
            source="manual",
            external_id=host,
            asset_id=asset.id,
            name=host,
            name_key=host.lower(),
        )
        session.add(record)
        await session.flush()
        session.add(OrganizationAssetGroupMember(group_id=group.id, record_id=record.id))
    await session.flush()


async def _open(session: AsyncSession, org_id: uuid.UUID, signal: CtemSignal) -> tuple[CtemCase | None, list[str]]:
    """Open *signal* as the gate does; the case it lands on and the names of the events it raised."""
    signal.organization_id = org_id
    session.add(signal)
    await session.flush()
    events = pending_events.PendingEvents()
    case = await case_open.open_from_signal(session, signal, events=events, now=NOW)
    await session.flush()
    return case, [name for name, _data, _id in events.items]


@pytest.mark.integration
@pytest.mark.usefixtures("_quiet")
async def test_a_blind_spot_joins_the_open_control_case_of_its_primary_asset() -> None:
    async with _database() as sessions, sessions() as session:
        org_id = await _org(session)
        case = await _control_case(session, org_id, _control_signal("eu-west-staging-worker-004"))
        signal = _blind_spot("eu-west-staging-worker-011")
        joined, raised = await _open(session, org_id, signal)
        assert joined is not None and joined.id == case.id
        assert case_topics.CASE_OPENED not in raised
        assert [c.id for c in await _cases(session, org_id)] == [case.id]
        assert signal.case_id == case.id and signal.state == "case_opened"
        joined_case = _joined(signal)
        assert joined_case is not None and joined_case["reason_code"] == scoped.JOINED_SCOPED_CASE_CODE
        assert joined_case["reason_params"]["case_id"] == str(case.id)
        issues = (await session.execute(select(CtemCaseIssue).where(CtemCaseIssue.case_id == case.id))).scalars().all()
        assert str(signal.id) in {i.external_id for i in issues}


@pytest.mark.integration
@pytest.mark.usefixtures("_quiet")
async def test_a_control_decay_joins_by_asset_group() -> None:
    async with _database() as sessions, sessions() as session:
        org_id = await _org(session)
        await _group(session, org_id, "Staging workers", ["worker-a", "worker-b"])
        case = await _control_case(session, org_id, _control_signal("worker-a", primary=None))
        signal = _control_signal("worker-b", primary=None)
        signal.evidence = {"state": "expired"}
        joined, _ = await _open(session, org_id, signal)
        assert joined is not None and joined.id == case.id
        joined_case = _joined(signal)
        assert joined_case is not None and joined_case["reason_params"]["via"] == "asset_group"
        assert len(await _cases(session, org_id)) == 1


@pytest.mark.integration
@pytest.mark.usefixtures("_quiet")
async def test_a_closed_case_is_never_joined() -> None:
    async with _database() as sessions, sessions() as session:
        org_id = await _org(session)
        closed = await _control_case(session, org_id, _control_signal("worker-a"), state="resolved")
        signal = _blind_spot("worker-b")
        opened, _ = await _open(session, org_id, signal)
        assert opened is not None and opened.id != closed.id
        assert _joined(signal) is None


@pytest.mark.integration
@pytest.mark.usefixtures("_quiet")
async def test_an_asset_outside_the_case_scope_opens_its_own_case() -> None:
    async with _database() as sessions, sessions() as session:
        org_id = await _org(session)
        case = await _control_case(session, org_id, _control_signal("worker-a"))
        signal = _blind_spot("billing-db-01", primary="Billing")
        opened, _ = await _open(session, org_id, signal)
        assert opened is not None and opened.id != case.id
        assert _joined(signal) is None
        assert len(await _cases(session, org_id)) == 2


def _coverage_finding(host: str, cause: str) -> CtemSignal:
    """A blind spot of a cause that rolls up, rated more urgent than the control case (P1, 24 hours)."""
    signal = _blind_spot(host, state=cause)
    if cause in ("version_unknown", "no_source"):
        signal.source_provider = "opencrq"
    else:
        signal.source_provider = "xtm_one"
        signal.evidence = {"event": coverage_causes.SENSOR_COVERAGE_EVENT, "detail": cause}
    signal.decision = {**_decision(PRIMARY), "severity": "P1", "sla_hours": 24}
    return signal


@pytest.mark.integration
@pytest.mark.usefixtures("_quiet")
async def test_a_finding_of_a_known_cause_goes_to_its_roll_up_never_to_the_control_case() -> None:
    """#6828: every cause opens its one roll-up beside the control case, which keeps its members and its urgency."""
    async with _database() as sessions, sessions() as session:
        org_id = await _org(session)
        case = await _control_case(session, org_id, _control_signal("worker-a"))
        due = case.sla_due_at
        for cause in coverage_causes.COVERAGE_CAUSES:
            first, second = _coverage_finding(f"{cause}-1", cause), _coverage_finding(f"{cause}-2", cause)
            opened, raised = await _open(session, org_id, first)
            assert opened is not None and opened.id != case.id
            assert opened.keys == [coverage_causes.coverage_cause_key(first.source_provider, cause)]
            assert case_topics.CASE_OPENED in raised
            joined, raised = await _open(session, org_id, second)
            assert joined is not None and joined.id == opened.id
            assert case_topics.CASE_OPENED not in raised
            assert _joined(first) is None and _joined(second) is None
        assert len(await _cases(session, org_id)) == 1 + len(coverage_causes.COVERAGE_CAUSES)
        issues = (await session.execute(select(CtemCaseIssue).where(CtemCaseIssue.case_id == case.id))).scalars().all()
        assert len(issues) == 1
        await session.refresh(case)
        assert (case.severity, case.sla_due_at) == ("P3", due)


@pytest.mark.integration
@pytest.mark.usefixtures("_quiet")
async def test_a_finding_on_another_control_goes_to_the_case_of_its_control() -> None:
    """#6828: two controls of one primary asset are two fixes, so two cases."""
    async with _database() as sessions, sessions() as session:
        org_id = await _org(session)
        case = await _control_case(session, org_id, _control_signal("worker-a"))
        cases = []
        for host in ("worker-b", "worker-c"):
            signal = _control_signal(host)
            signal.evidence = {"state": "regressed", "control": "Disk encryption"}
            opened, _ = await _open(session, org_id, signal)
            assert opened is not None and _joined(signal) is None
            cases.append(opened)
        assert cases[0].id == cases[1].id != case.id
        assert cases[0].keys == ["restore_control:control/disk encryption"]
