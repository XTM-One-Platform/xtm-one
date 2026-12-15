# SPDX-License-Identifier: Apache-2.0

"""#4300: a declared host's drift exposure is judged on the latest observation, never on the frozen drift."""

from __future__ import annotations

import uuid
from datetime import timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from app.models.ctem_case import (OPEN_STATES, CtemCase, CtemCaseEvent,
                                  CtemCaseIssue)
from app.models.ctem_signal import CtemSignal
from app.models.ctem_surface_observation import CtemSurfaceObservation
from app.services import ctem_case_drift_declared as drift
from app.services import ctem_case_loop as loop
from app.services import ctem_case_rescope as rescope
from app.services.organization.profile import AttackSurfacePass
from sqlalchemy import select
from tests.test_ctem_case_drift_declared_4026 import (NOW, _asset, _database,
                                                      _declared_hosts,
                                                      _drift_case, _org)
from tests.test_ctem_case_rescope_surface_drift_4201 import (_drift,
                                                             _host_signal)

HOST = "ssh.corp.example"
#: A passive sighting older than the default 14-day window, as the frozen production cases were by then.
DRIFT_AT = NOW - timedelta(days=20)


def _row(ports: list[dict[str, Any]], *, days_ago: float) -> Any:
    return SimpleNamespace(host=HOST, ip="", ports=ports, last_seen_at=NOW - timedelta(days=days_ago))


def _exposure(**kw: Any) -> drift.Exposure:
    return drift.current_exposure({"ports": ["22/tcp"]}, seen_at=kw.pop("seen_at", DRIFT_AT), now=NOW, **kw)


# ── the rule, pure ──────────────────────────────────────────────────────


def test_the_window_is_a_profile_setting_with_a_default_of_14_days() -> None:
    assert AttackSurfacePass().drift_exposure_max_age_days == 14 == drift.DEFAULT_MAX_AGE_DAYS
    with pytest.raises(ValueError):
        AttackSurfacePass(drift_exposure_max_age_days=0)


def test_a_newer_baseline_without_the_port_shows_it_gone() -> None:
    seen = _exposure(baseline=_row([{"port": 443, "transport": "tcp"}], days_ago=1))
    assert seen.state == drift.GONE and seen.source == "baseline"
    assert "no longer sees 22/tcp" in seen.line and seen.at == NOW - timedelta(days=1)


def test_a_newer_conclusive_validation_shows_it_gone() -> None:
    validations = [
        {"provider": "nmap", "ref": "scan-7", "result": "passed", "at": (NOW - timedelta(days=1)).isoformat()}
    ]
    seen = _exposure(validations=validations)
    assert seen.state == drift.GONE and seen.source == "validation" and "scan-7" in seen.line
    # An inconclusive pass proves nothing; a validation older than the drift is not newer evidence.
    assert _exposure(validations=[{**validations[0], "conclusive": False}], max_age_days=30).state == drift.EXPOSED
    old = [{**validations[0], "at": (DRIFT_AT - timedelta(days=1)).isoformat()}]
    assert _exposure(validations=old, max_age_days=30).state == drift.EXPOSED


def test_a_validation_wins_over_the_baseline() -> None:
    failed = [{"provider": "nmap", "ref": "scan-8", "result": "failed", "at": (NOW - timedelta(hours=1)).isoformat()}]
    seen = _exposure(validations=failed, baseline=_row([], days_ago=1))
    assert seen.state == drift.EXPOSED and seen.source == "validation"


def test_an_old_sighting_with_no_newer_evidence_is_not_current() -> None:
    assert _exposure().state == drift.AGED
    assert _exposure(max_age_days=30).state == drift.EXPOSED
    # A baseline older than the drift is not newer evidence; an unknown sighting time is never aged.
    assert _exposure(baseline=_row([], days_ago=21)).state == drift.AGED
    assert _exposure(seen_at=None).state == drift.EXPOSED


def test_a_baseline_within_the_window_still_showing_the_port_keeps_it() -> None:
    seen = _exposure(baseline=_row([{"port": 22, "transport": "tcp"}, {"port": 443, "transport": "tcp"}], days_ago=1))
    assert seen.state == drift.EXPOSED and seen.exposure == ("22/tcp",)
    stale = _exposure(baseline=_row([{"port": 22, "transport": "tcp"}], days_ago=1), max_age_days=0)
    assert stale.state == drift.AGED


def test_nothing_recorded_is_quiet() -> None:
    assert drift.current_exposure({"ports": []}, seen_at=DRIFT_AT, now=NOW).state == drift.QUIET


def _verdict(*, row: Any = None, validations: Any = None, max_age_days: int = 14) -> rescope.Verdict:
    context = _drift(SimpleNamespace(name=HOST, external_id="", fqdn="", ip=[], hostname="", source="intune", owner=""))
    context = rescope.DriftContext(
        declared=context.declared,
        domains=context.domains,
        latest_pass_at=context.latest_pass_at,
        max_age_days=max_age_days,
    )
    signal = _host_signal(HOST)
    signal.evidence = {"ports": ["22/tcp"]}
    signal.last_seen_at = DRIFT_AT
    return rescope.decide_member(
        signal,
        records={},
        sync_ids=set(),
        hosts={HOST: row} if row is not None else {},
        now=NOW,
        stale_days=14,
        drift=context,
        validations=validations,
    )


def test_the_rescope_verdict_agrees_with_the_sweep() -> None:
    gone = _verdict(row=_row([], days_ago=1))
    assert not gone.holds and gone.reason == rescope.EXPOSURE_GONE
    aged = _verdict()
    assert not aged.holds and aged.reason == rescope.EXPOSURE_NOT_CURRENT
    kept = _verdict(row=_row([{"port": 22, "transport": "tcp"}], days_ago=1))
    assert kept.holds and kept.reason == rescope.DECLARED_BUT_EXPOSED
    assert _verdict(max_age_days=30).holds


# ── the sweep, on PostgreSQL ────────────────────────────────────────────


async def _exposed_case(session: Any, org: uuid.UUID) -> tuple[CtemCase, CtemSignal]:
    case, signal = await _drift_case(session, org, host=HOST)
    signal.evidence = {"ips": ["203.0.113.35"], "ports": ["22/tcp"]}
    signal.first_seen_at = signal.last_seen_at = DRIFT_AT
    await session.flush()
    return case, signal


def _baseline(org: uuid.UUID, ports: list[dict[str, Any]], *, days_ago: float) -> CtemSurfaceObservation:
    at = NOW - timedelta(days=days_ago)
    return CtemSurfaceObservation(
        organization_id=org, host=HOST, ip="203.0.113.35", ports=ports, first_seen_at=DRIFT_AT, last_seen_at=at
    )


@pytest.mark.integration
async def test_a_newer_pass_without_the_port_resolves_the_case_fixed(monkeypatch: pytest.MonkeyPatch) -> None:
    _declared_hosts(monkeypatch, _asset(HOST, owner="ops"), holds=False)
    async with _database() as sessions:
        async with sessions() as session:
            org = await _org(session)
            case, _signal = await _exposed_case(session, org)
            session.add(_baseline(org, [{"port": 443, "transport": "tcp"}], days_ago=1))
            await session.commit()
            case_id = case.id
        async with sessions() as session:
            assert await drift.close_declared_drift_cases(session, events=loop.PendingEvents(), now=NOW) == 1
            await session.commit()
        async with sessions() as session:
            done = await session.get(CtemCase, case_id)
            assert done is not None and done.state == "resolved" and done.resolution_kind == drift.FIXED
            reason = (
                await session.execute(
                    select(CtemCaseEvent.reason).where(
                        CtemCaseEvent.case_id == case_id,
                        CtemCaseEvent.kind == "state",
                        CtemCaseEvent.evidence == drift.GONE_EVIDENCE,
                    )
                )
            ).scalar_one()
            assert (
                reason is not None
                and "no longer sees 22/tcp" in reason
                and (NOW - timedelta(days=1)).isoformat() in reason
            )


@pytest.mark.integration
async def test_a_newer_conclusive_retest_resolves_the_case_fixed(monkeypatch: pytest.MonkeyPatch) -> None:
    _declared_hosts(monkeypatch, _asset(HOST, owner="ops"), holds=False)
    async with _database() as sessions:
        async with sessions() as session:
            org = await _org(session)
            case, _signal = await _exposed_case(session, org)
            case.validations = [
                {
                    "provider": "nmap",
                    "ref": "retest-1",
                    "result": "passed",
                    "at": (NOW - timedelta(hours=2)).isoformat(),
                }
            ]
            await session.commit()
            case_id = case.id
        async with sessions() as session:
            assert await drift.close_declared_drift_cases(session, now=NOW) == 1
            await session.commit()
        async with sessions() as session:
            done = await session.get(CtemCase, case_id)
            assert done is not None and done.state == "resolved" and done.resolution_kind == drift.FIXED


@pytest.mark.integration
async def test_a_baseline_still_showing_the_port_keeps_the_case_open(monkeypatch: pytest.MonkeyPatch) -> None:
    _declared_hosts(monkeypatch, _asset(HOST, owner="ops"), holds=False)
    async with _database() as sessions:
        async with sessions() as session:
            org = await _org(session)
            case, _signal = await _exposed_case(session, org)
            session.add(_baseline(org, [{"port": 22, "transport": "tcp"}], days_ago=1))
            await session.commit()
            case_id = case.id
        async with sessions() as session:
            assert await drift.close_declared_drift_cases(session, now=NOW) == 0
            await session.commit()
        async with sessions() as session:
            kept = await session.get(CtemCase, case_id)
            assert kept is not None and kept.state in OPEN_STATES
            assert kept.title.startswith(f"Exposure of a declared host: {HOST}")


@pytest.mark.integration
async def test_an_old_sighting_is_neither_kept_open_nor_reopened(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services import ctem_cases as rules

    _declared_hosts(monkeypatch, _asset(HOST, owner="ops"), holds=False)
    async with _database() as sessions:
        async with sessions() as session:
            org = await _org(session)
            open_case, _ = await _exposed_case(session, org)
            closed_case, closed_signal = await _drift_case(session, org, host="old.corp.example")
            closed_signal.evidence = {"ports": ["9100/tcp"]}
            closed_signal.first_seen_at = closed_signal.last_seen_at = DRIFT_AT
            member = (
                await session.execute(select(CtemCaseIssue).where(CtemCaseIssue.case_id == closed_case.id))
            ).scalar_one()
            member.open = False
            session.add(
                loop._event(
                    closed_case.id,
                    rules.SYSTEM_ACTOR,
                    "issue_closed",
                    DRIFT_AT,
                    issue=f"{loop.SIGNAL_SOURCE}:{closed_signal.id}",
                    evidence=drift.DECLARED_SINCE,
                )
            )
            session.add(loop._transition(closed_case, "resolved", DRIFT_AT, evidence=drift.DECLARED_SINCE))
            closed_case.resolution_kind = drift.RESOLUTION
            await session.commit()
            ids = (open_case.id, closed_case.id)
        for _ in range(2):
            async with sessions() as session:
                await drift.close_declared_drift_cases(session, now=NOW)
                await session.commit()
        async with sessions() as session:
            aged = await session.get(CtemCase, ids[0])
            assert aged is not None and aged.state == "resolved" and aged.resolution_kind == drift.RESOLUTION
            still = await session.get(CtemCase, ids[1])
            assert still is not None and still.state == "resolved"
            notes = (
                await session.execute(
                    select(CtemCaseEvent.id).where(
                        CtemCaseEvent.case_id == ids[1], CtemCaseEvent.evidence == drift.NOT_REOPENED
                    )
                )
            ).all()
            assert len(notes) == 1  # noted once, then left out of the heal batch
            assert await drift.reopen_exposed_declared_cases(session, now=NOW) == 0
