# SPDX-License-Identifier: Apache-2.0

"""#4235: a drift on a host declared since that records open ports is never closed on the declared rule."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any

import pytest
from app.models.ctem_case import (OPEN_STATES, CtemCase, CtemCaseEvent,
                                  CtemCaseIssue)
from app.models.ctem_signal import CtemSignal
from app.services import ctem_case_drift_declared as drift
from app.services import ctem_case_loop as loop
from app.services import ctem_case_rescope as rescope
from sqlalchemy import select
from tests.test_ctem_case_drift_declared_4026 import (HOST, NO_DB, NOW, _asset,
                                                      _database,
                                                      _declared_hosts,
                                                      _drift_case, _index,
                                                      _org, _signal)
from tests.test_ctem_case_rescope_4181 import _Db, world
from tests.test_ctem_case_rescope_surface_drift_4201 import _drift
from tests.test_ctem_case_rescope_surface_drift_4201 import \
    _drift_case as _rescope_case
from tests.test_ctem_case_rescope_surface_drift_4201 import (_host_signal,
                                                             _run, drift_world)

__all__ = ["drift_world", "world"]  # fixtures this module requests

PORTS = {
    "quiet.corp.example": [],
    "ssh.corp.example": ["22/tcp"],
    "k8s.corp.example": ["6443/tcp", "10250/tcp"],
}


# ── the rule, pure ──────────────────────────────────────────────────────


def test_the_exposure_is_read_from_ports_services_and_cves() -> None:
    assert drift.exposure_of({"ports": []}) == []
    assert drift.exposure_of({"ips": ["203.0.113.35"]}) == []
    assert drift.exposure_of(None) == []
    assert drift.exposure_of({"ports": ["22/tcp", "22/tcp"]}) == ["22/tcp"]
    assert drift.exposure_of({"services": [{"port": 443, "transport": "tcp", "product": "nginx"}]}) == ["443/tcp nginx"]
    assert drift.exposure_of({"cves": ["CVE-2026-0001"]}) == ["CVE-2026-0001"]


def test_the_title_names_the_host_the_record_and_the_ports() -> None:
    title = drift.exposed_title(HOST, {"name": "kibana-vm"}, ["6443/tcp", "10250/tcp"])
    assert title == f"Exposure of a declared host: {HOST} (record kibana-vm) answers on 6443/tcp, 10250/tcp"
    assert len(drift.exposed_title(HOST, {"name": "x"}, [f"{p}/tcp" for p in range(400)])) <= 300


@pytest.mark.asyncio
async def test_a_new_drift_signal_with_ports_on_a_declared_host_is_not_discarded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def index(_db: object, _org: object) -> Any:
        return _index(_asset(HOST, owner="web team"))

    monkeypatch.setattr(drift, "declared_index", index)
    signal = _signal(evidence={"ips": ["203.0.113.35"], "ports": ["22/tcp"]})
    assert await drift.drop_if_declared(NO_DB, signal, now=NOW) is False
    assert signal.state == "confirmed"
    assert signal.evidence["ports"] == ["22/tcp"] and signal.evidence[drift.RECORD_KEY]["name"] == HOST
    # Regression (#4026): no recorded port, it is discarded as before.
    quiet = _signal(evidence={"ips": ["203.0.113.35"], "ports": []})
    assert await drift.drop_if_declared(NO_DB, quiet, now=NOW) is True
    assert quiet.state == "discarded" and quiet.decision["reason_code"] == drift.REASON_CODE


def test_the_rescope_rule_keeps_a_declared_host_that_answers() -> None:
    context = _drift(
        SimpleNamespace(name="vpn.example.com", external_id="", fqdn="", ip=[], hostname="", source="intune", owner="")
    )
    exposed = _host_signal("vpn.example.com")
    exposed.evidence = {"ports": ["22/tcp"]}
    verdict = rescope.decide_member(
        exposed, records={}, sync_ids=set(), hosts={}, now=NOW, stale_days=14, drift=context
    )
    assert verdict.holds and verdict.reason == rescope.DECLARED_BUT_EXPOSED and "22/tcp" in verdict.evidence


def test_the_rescope_rule_keeps_a_declared_openaev_asset_with_a_cve() -> None:
    context = _drift(
        SimpleNamespace(name="LAPTOP-42", external_id="", fqdn="", ip=[], hostname="", source="intune", owner="")
    )
    signal = SimpleNamespace(
        id=uuid.uuid4(),
        trigger_path="surface_drift",
        dedupe_key=f"surface_drift:openaev:{uuid.uuid4()}",
        evidence={"assets": ["LAPTOP-42"], "cves": ["CVE-2026-0001"]},
    )
    verdict = rescope.decide_member(signal, records={}, sync_ids=set(), hosts={}, now=NOW, stale_days=14, drift=context)
    assert verdict.holds and verdict.reason == rescope.DECLARED_BUT_EXPOSED


async def test_rescope_closes_only_the_drift_with_no_recorded_port(drift_world: SimpleNamespace) -> None:
    drift_world.declared = [
        SimpleNamespace(name=h, external_id="", fqdn="", ip=[], hostname="", source="openaev", owner="") for h in PORTS
    ]
    cases = {}
    for host, ports in PORTS.items():
        signal = _host_signal(host)
        signal.evidence = {"ports": ports}
        cases[host] = _rescope_case(drift_world, [signal])
    out = await _run(drift_world, _Db(), trigger_paths=["surface_drift"])
    assert out["would_close"] == 1 and out["case_ids_closing"] == [str(cases["quiet.corp.example"].id)]
    assert out["kept_open_by_reason"] == {rescope.DECLARED_BUT_EXPOSED: 2}


# ── the sweep, on PostgreSQL ────────────────────────────────────────────


async def _three(session: Any, org: uuid.UUID) -> dict[str, tuple[CtemCase, CtemSignal]]:
    out = {}
    for host, ports in PORTS.items():
        case, signal = await _drift_case(session, org, host=host)
        signal.evidence = {"ips": ["203.0.113.35"], "ports": ports}
        out[host] = (case, signal)
    await session.flush()
    return out


def _declare_all(monkeypatch: pytest.MonkeyPatch, *, holds: bool) -> None:
    _declared_hosts(monkeypatch, *(_asset(h, owner="ops") for h in PORTS), holds=holds)


@pytest.mark.integration
async def test_below_full_gates_only_the_quiet_drift_resolves(monkeypatch: pytest.MonkeyPatch) -> None:
    _declare_all(monkeypatch, holds=False)
    async with _database() as sessions:
        async with sessions() as session:
            org = await _org(session)
            made = await _three(session, org)
            await session.commit()
            ids = {h: (c.id, s.id) for h, (c, s) in made.items()}
        for _ in range(2):
            async with sessions() as session:
                await drift.close_declared_drift_cases(session, events=loop.PendingEvents(), now=NOW)
                await session.commit()
        async with sessions() as session:
            quiet = await session.get(CtemCase, ids["quiet.corp.example"][0])
            assert quiet is not None and quiet.state == "resolved"
            for host in ("ssh.corp.example", "k8s.corp.example"):
                case = await session.get(CtemCase, ids[host][0])
                assert case is not None and case.state == "waiting_decision"
                assert case.title.startswith(f"Exposure of a declared host: {host} (record {host})")
                signal = await session.get(CtemSignal, ids[host][1])
                assert signal is not None
                assert signal.evidence["ports"] == PORTS[host]
                assert signal.evidence[drift.RECORD_KEY]["name"] == host
                notes = (
                    await session.execute(
                        select(CtemCaseEvent.reason).where(
                            CtemCaseEvent.case_id == case.id, CtemCaseEvent.evidence == drift.EXPOSED_EVIDENCE
                        )
                    )
                ).all()
                assert len(notes) == 1  # the second sweep writes nothing more


@pytest.mark.integration
async def test_at_full_gates_only_the_quiet_drift_is_proposed(monkeypatch: pytest.MonkeyPatch) -> None:
    _declare_all(monkeypatch, holds=True)
    async with _database() as sessions:
        async with sessions() as session:
            org = await _org(session)
            made = await _three(session, org)
            await session.commit()
            ids = {h: c.id for h, (c, _s) in made.items()}
        async with sessions() as session:
            assert await drift.close_declared_drift_cases(session, now=NOW) == 0
            await session.commit()
        async with sessions() as session:
            for host, case_id in ids.items():
                case = await session.get(CtemCase, case_id)
                assert case is not None and case.state == "waiting_decision"
                proposed = (
                    await session.execute(
                        select(CtemCaseEvent.reason).where(
                            CtemCaseEvent.case_id == case_id,
                            CtemCaseEvent.kind == "note",
                            CtemCaseEvent.evidence == drift.DECLARED_SINCE,
                        )
                    )
                ).all()
                assert len(proposed) == (1 if host == "quiet.corp.example" else 0)


async def _close_all_declared(session: Any, made: dict[str, tuple[CtemCase, CtemSignal]]) -> None:
    """The close the sweep made before the guard, on every case."""
    from app.services import ctem_cases as rules

    for case, signal in made.values():
        member = (await session.execute(select(CtemCaseIssue).where(CtemCaseIssue.case_id == case.id))).scalar_one()
        member.open = False
        session.add(
            loop._event(
                case.id,
                rules.SYSTEM_ACTOR,
                "issue_closed",
                NOW,
                issue=f"{loop.SIGNAL_SOURCE}:{signal.id}",
                evidence=drift.DECLARED_SINCE,
            )
        )
        session.add(loop._transition(case, "resolved", NOW, evidence=drift.DECLARED_SINCE))
        case.resolution_kind = drift.RESOLUTION


@pytest.mark.integration
async def test_the_reopen_batch_reads_only_cases_whose_closed_members_record_an_exposure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A batch of 2 for 3 closed cases, one of them quiet: the quiet close is never read, so the two
    # exposed cases reopen in one pass whatever the order the database returns.
    monkeypatch.setattr(drift, "HEAL_BATCH", 2)
    async with _database() as sessions:
        async with sessions() as session:
            org = await _org(session)
            made = await _three(session, org)
            await _close_all_declared(session, made)
            await session.commit()
            ids = {h: c.id for h, (c, _s) in made.items()}
        async with sessions() as session:
            assert await drift.reopen_exposed_declared_cases(session, now=NOW) == 2
            await session.commit()
        async with sessions() as session:
            quiet = await session.get(CtemCase, ids["quiet.corp.example"])
            assert quiet is not None and quiet.state == "resolved"
            for host in ("ssh.corp.example", "k8s.corp.example"):
                kept = await session.get(CtemCase, ids[host])
                assert kept is not None and kept.state in OPEN_STATES
        async with sessions() as session:
            assert await drift.reopen_exposed_declared_cases(session, now=NOW) == 0


@pytest.mark.integration
async def test_a_case_closed_declared_over_open_ports_is_reopened_once(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services import ctem_cases as rules

    _declare_all(monkeypatch, holds=False)
    async with _database() as sessions:
        async with sessions() as session:
            org = await _org(session)
            made = await _three(session, org)
            # The close the sweep made before the guard, on every case.
            for case, signal in made.values():
                member = (
                    await session.execute(select(CtemCaseIssue).where(CtemCaseIssue.case_id == case.id))
                ).scalar_one()
                member.open = False
                session.add(
                    loop._event(
                        case.id,
                        rules.SYSTEM_ACTOR,
                        "issue_closed",
                        NOW,
                        issue=f"{loop.SIGNAL_SOURCE}:{signal.id}",
                        evidence=drift.DECLARED_SINCE,
                    )
                )
                session.add(loop._transition(case, "resolved", NOW, evidence=drift.DECLARED_SINCE))
                case.resolution_kind = drift.RESOLUTION
            await session.commit()
            ids = {h: c.id for h, (c, _s) in made.items()}
        for _ in range(2):
            async with sessions() as session:
                events = loop.PendingEvents()
                await drift.close_declared_drift_cases(session, events=events, now=NOW)
                await session.commit()
        async with sessions() as session:
            quiet = await session.get(CtemCase, ids["quiet.corp.example"])
            assert quiet is not None and quiet.state == "resolved"
            for host in ("ssh.corp.example", "k8s.corp.example"):
                kept = await session.get(CtemCase, ids[host])
                assert kept is not None and kept.state in OPEN_STATES and kept.resolution_kind is None
                assert kept.title.startswith("Exposure of a declared host")
                reopens = (
                    await session.execute(
                        select(CtemCaseEvent.id).where(
                            CtemCaseEvent.case_id == kept.id,
                            CtemCaseEvent.kind == "state",
                            CtemCaseEvent.reason == drift.REOPEN_REASON,
                        )
                    )
                ).all()
                assert len(reopens) == 1
