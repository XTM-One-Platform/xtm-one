"""Waiting OpenCRQ blind spots never reopen a coverage case after its close (#5600).

A ``version_unknown`` blind spot that the opening budget or the per-pass cap left waiting
(confirmed, no case id) was never settled: the pass skipped its covered device, the covered
close read only signals already in a case, and a coverage roll-up resolved not relevant left
them confirmed, so the next case-opening pass opened the cause's case again.
"""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ctem_case import CtemCase
from app.models.ctem_signal import CtemSignal
from app.services.ctem.cases import case_open, coverage_cases, member_close
from app.services.ctem.cases.cases_store import update_case
from app.services.ctem.risks import case_events
from app.services.ctem.scoping import pending_events, same_upgrade
from app.services.ctem.scoping import scope_gate_store as scope_gate
from tests.test_ctem_coverage_rollup_5587 import (  # noqa: F401 - _quiet is a fixture
    NOW,
    _database,
    _open_cases,
    _org,
    _per_device_case,
    _quiet,
    _signal,
)


async def _waiting(
    session: AsyncSession, org_id: uuid.UUID, asset_id: str, *, state: str = "version_unknown"
) -> CtemSignal:
    signal = _signal(asset_id, state=state)
    signal.organization_id = org_id
    session.add(signal)
    await session.flush()
    return signal


@pytest.mark.integration
@pytest.mark.usefixtures("_quiet")
async def test_a_covered_device_waiting_for_its_case_is_set_aside() -> None:
    async with _database() as sessions, sessions() as session:
        org_id = await _org(session)
        covered = await _waiting(session, org_id, "a1")
        other = await _waiting(session, org_id, "a2")
        await member_close.close_covered(session, organization_id=org_id, covered_asset_ids={"a1"}, now=NOW)
        await session.flush()
        assert covered.state == "discarded" and covered.case_id is None
        assert scope_gate.dismissed(covered)
        assert case_events.COVERED_BY_INVENTORY in (covered.decision or {})["reason"]
        assert other.state == "confirmed"


@pytest.mark.integration
@pytest.mark.usefixtures("_quiet")
async def test_a_coverage_case_closed_not_relevant_takes_its_waiting_blind_spots() -> None:
    async with _database() as sessions, sessions() as session:
        org_id = await _org(session)
        for n in range(2):
            await _per_device_case(session, org_id, _signal(f"a{n}"), n)
        await coverage_cases.merge_coverage_cases(session, vertical="cyber", events=None, now=NOW)
        await session.flush()
        (case,) = await _open_cases(session, org_id)
        waiting = [await _waiting(session, org_id, f"w{n}") for n in range(3)]
        foreign = await _waiting(session, org_id, "x1", state="no_source")
        await update_case(
            session,
            case,
            actor="analyst",
            actor_kind="user",
            state="resolved",
            resolution_kind=same_upgrade.NOT_RELEVANT,
            reason="not relevant",
            evidence="the devices report their OS version through another source",
            now=NOW,
        )
        await session.flush()
        assert {s.state for s in waiting} == {"discarded"}
        assert all(scope_gate.dismissed(s) for s in waiting)
        assert foreign.state == "confirmed"
        counts: dict[str, int] = {"opened": 0, "joined": 0, "skipped": 0}
        await case_open.open_waiting(
            session, vertical="cyber", events=pending_events.PendingEvents(), now=NOW, counts=counts
        )
        await session.flush()
        assert all(c.id != case.id for c in await _open_cases(session, org_id))
        assert counts["opened"] + counts["joined"] <= 1  # the foreign no_source signal alone


@pytest.mark.integration
@pytest.mark.usefixtures("_quiet")
async def test_another_case_closed_not_relevant_leaves_the_blind_spots_waiting() -> None:
    async with _database() as sessions, sessions() as session:
        org_id = await _org(session)
        case = CtemCase(
            id=uuid.uuid4(),
            organization_id=org_id,
            vertical="cyber",
            title="Patch the VPN",
            remediation_kind="patch",
            keys=["patch:cve/CVE-2026-0001"],
            pinned_issues=[],
            state="new",
            state_since=NOW,
            trigger_path="cve",
            risk_scenario_ids=[],
            severity="P3",
            sla_due_at=NOW,
            tickets=[],
            validations=[],
            validation_plan=False,
            created_at=NOW,
        )
        session.add(case)
        waiting = await _waiting(session, org_id, "w1")
        await session.flush()
        assert await coverage_cases.settle_waiting_of_closed_cause(session, case, now=NOW) == 0
        assert waiting.state == "confirmed"


@pytest.mark.integration
async def test_a_signal_of_a_closed_case_is_still_skipped_by_a_bulk_dismiss() -> None:
    """The decided answer (#5600): the case owns its members, open or closed; the dismiss skips them."""
    async with _database() as sessions, sessions() as session:
        org_id = await _org(session)
        signal = _signal("a1")
        await _per_device_case(session, org_id, signal, 0)
        counts = await scope_gate.triage(
            session, [signal], action="dismiss", actor="analyst", evaluator_id=None, now=NOW
        )
        assert counts["skipped"] == 1 and signal.state == "case_opened"
