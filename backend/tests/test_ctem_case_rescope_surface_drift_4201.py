# SPDX-License-Identifier: Apache-2.0

"""#4201: re-scope open ``surface_drift`` cases (attack-surface ``new_host``, OpenAEV ``asset_created``)."""

from __future__ import annotations

import uuid
from datetime import timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from app.services.ctem.cases import case_rescope as rescope
from app.services.ctem.cases import case_rescope_run
from tests.test_ctem_case_rescope_4181 import NOW, ORG, _Db, world

__all__ = ["world"]  # the #4181 fake session, a fixture this module requests

DOMAINS = ("example.com",)


def _asset(name: str, *, ip: tuple[str, ...] = (), external_id: str = "", hostname: str = "") -> Any:
    return SimpleNamespace(
        name=name,
        external_id=external_id,
        fqdn="",
        ip=list(ip),
        hostname=hostname,
        source="intune",
        asset_owner="it-ops",
    )


def _drift(*assets: Any, excluded: tuple[str, ...] = (), latest_hours: int | None = 1) -> rescope.DriftContext:
    from app.services.ctem.cases.observed_hosts import declared_hosts

    profile = SimpleNamespace(owned_domains=list(DOMAINS), assets_exposure=list(assets))
    return rescope.DriftContext(
        declared=declared_hosts(profile),
        excluded=excluded,
        domains=DOMAINS,
        ranges=(),
        latest_pass_at=None if latest_hours is None else NOW - timedelta(hours=latest_hours),
    )


def _host_signal(host: str, *, ip: str = "") -> Any:
    return SimpleNamespace(
        id=uuid.uuid4(),
        trigger_path="surface_drift",
        dedupe_key=f"surface_drift:attack_surface:{host}:new_host",
        subject_ref=host,
        evidence={"ips": [ip]} if ip else {},
        decision={"outcome": "case"},
        state="case_opened",
        updated_at=None,
    )


def _asset_signal(**evidence: Any) -> Any:
    asset_id = str(uuid.uuid4())
    return SimpleNamespace(
        id=uuid.uuid4(),
        trigger_path="surface_drift",
        dedupe_key=f"surface_drift:openaev:{asset_id}",
        subject_ref=f"openaev asset {asset_id}",
        evidence={"event": "asset_created", "resource_type": "asset", **evidence},
        decision={"outcome": "case"},
        state="case_opened",
        updated_at=None,
    )


def _row(host: str, hours: int = 0, ip: str = "") -> Any:
    return SimpleNamespace(host=host, ip=ip, last_seen_at=NOW - timedelta(hours=hours))


def _decide(signal: Any, drift: rescope.DriftContext | None, hosts: Any = None) -> rescope.Verdict:
    return rescope.decide_member(
        signal, records={}, sync_ids=set(), hosts=hosts or {}, now=NOW, stale_days=14, drift=drift
    )


# ── the member rule (pure) ──────────────────────────────────────────────


def test_a_host_now_declared_no_longer_holds_with_the_record_as_evidence() -> None:
    signal = _host_signal("vpn.example.com")
    verdict = _decide(signal, _drift(_asset("vpn.example.com")), {"vpn.example.com": _row("vpn.example.com")})
    assert not verdict.holds and verdict.reason == rescope.DECLARED
    assert "record vpn.example.com" in verdict.evidence and "owner it-ops" in verdict.evidence


def test_a_host_declared_by_its_address_no_longer_holds() -> None:
    signal = _host_signal("10.0.0.5", ip="10.0.0.5")
    assert _decide(signal, _drift(_asset("srv-05", ip=("10.0.0.5",))), {}).reason == rescope.DECLARED


def test_a_host_now_excluded_no_longer_holds() -> None:
    signal = _host_signal("dev.example.com")
    verdict = _decide(signal, _drift(excluded=("dev.*",)), {"dev.example.com": _row("dev.example.com")})
    assert verdict.reason == rescope.EXCLUDED and "dev.*" in verdict.evidence


def test_a_host_the_latest_pass_saw_outside_the_scope_no_longer_holds() -> None:
    signal = _host_signal("www.other.org")
    verdict = _decide(signal, _drift(), {"www.other.org": _row("www.other.org")})
    assert verdict.reason == rescope.OUT_OF_SCOPE


def test_a_host_still_undeclared_and_in_scope_holds() -> None:
    signal = _host_signal("new.example.com")
    assert _decide(signal, _drift(), {"new.example.com": _row("new.example.com")}).reason == rescope.STILL_DRIFTING


def test_a_host_the_platform_cannot_read_holds() -> None:
    signal = _host_signal("gone.other.org")
    # No baseline row: the pass cannot tell where the host stands.
    assert _decide(signal, _drift(), {}).reason == rescope.NOT_READABLE
    # A baseline row older than the latest pass: never decided out of scope on a stale read.
    assert _decide(signal, _drift(), {"gone.other.org": _row("gone.other.org", hours=48)}).holds
    # No committed pass at all.
    assert _decide(signal, _drift(latest_hours=None), {"gone.other.org": _row("gone.other.org")}).reason == (
        rescope.NOT_READABLE
    )
    # The inventory itself was unreadable.
    assert _decide(signal, None).reason == rescope.NOT_READABLE


def test_an_openaev_asset_now_declared_closes_and_one_undeclared_still_drifts() -> None:
    drift = _drift(_asset("LAPTOP-42", hostname="laptop-42", external_id="edr-9"))
    by_name = _asset_signal(assets=["LAPTOP-42"])
    by_hostname = _asset_signal(hostnames=["laptop-42.example.com"])
    by_reference = _asset_signal(external_references=["edr-9"])
    stranger = _asset_signal(assets=["unknown-box"], hostnames=["unknown-box"])
    assert _decide(by_name, drift).reason == rescope.DECLARED
    assert _decide(by_hostname, drift).reason == rescope.DECLARED
    assert "external reference edr-9" in _decide(by_reference, drift).evidence
    assert _decide(stranger, drift).reason == rescope.STILL_DRIFTING


def test_an_openaev_asset_with_no_identity_key_holds() -> None:
    assert _decide(_asset_signal(), _drift(_asset("x"))).reason == rescope.NOT_READABLE


def test_another_drift_detail_or_source_has_no_rule() -> None:
    port = SimpleNamespace(
        id=uuid.uuid4(),
        trigger_path="surface_drift",
        dedupe_key="surface_drift:attack_surface:a.example.com:port:22",
        evidence={},
    )
    runzero = SimpleNamespace(
        id=uuid.uuid4(), trigger_path="surface_drift", dedupe_key="surface_drift:runzero:abc", evidence={}
    )
    assert _decide(port, _drift()).reason == rescope.NO_RULE
    assert _decide(runzero, _drift()).reason == rescope.NO_RULE


def test_the_new_host_key_is_freed_from_the_baseline() -> None:
    assert rescope._surface_host("surface_drift:attack_surface:vpn.example.com:new_host") == "vpn.example.com"
    assert rescope._surface_host("stale_asset:attack_surface:www.example.com:unseen") == "www.example.com"
    assert rescope._surface_host("surface_drift:openaev:abc") == ""


# ── the run, over the #4181 fake session ────────────────────────────────


@pytest.fixture
def drift_world(world: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    world.hosts = {}
    world.declared = [_asset("vpn.example.com"), _asset("mail.example.com")]
    world.gated = set()
    world.proposed = []

    async def _hosts(_db: Any, _org: Any, _s: Any) -> Any:
        return world.hosts

    async def _ctx(_db: Any, _org: Any, _profile: Any) -> Any:
        return _drift(*world.declared)

    async def _gate(_db: Any, case: Any) -> bool:
        return case.id in world.gated

    async def _propose(_db: Any, case: Any, *, reason: str, resolution: str, now: Any) -> bool:
        world.proposed.append((case.id, reason))
        return True

    monkeypatch.setattr(rescope, "_hosts", _hosts)
    monkeypatch.setattr(rescope, "_drift_context", _ctx)
    monkeypatch.setattr(rescope, "_gate_holds", _gate)
    monkeypatch.setattr(rescope, "_propose_close", _propose)
    return world


def _drift_case(state: SimpleNamespace, signals: list[Any], *, validation_plan: bool = False, others: int = 0) -> Any:
    case = SimpleNamespace(
        id=uuid.uuid4(),
        trigger_path="surface_drift",
        state="waiting_decision",
        state_since=None,
        validation_plan=validation_plan,
        resolution_kind=None,
        vertical="cyber",
        demo=False,
        accepted_reason=None,
        accepted_until=None,
        title="Attack-surface drift",
        organization_id=ORG,
    )
    rows = []
    for s in signals:
        state.signals[str(s.id)] = s
        rows.append(SimpleNamespace(case_id=case.id, source="signal", external_id=str(s.id), open=True))
        host = rescope._surface_host(s.dedupe_key)
        if host:
            state.hosts[host] = _row(host)
    for _ in range(others):
        rows.append(SimpleNamespace(case_id=case.id, source="opencti", external_id=str(uuid.uuid4()), open=True))
    state.cases.append(case)
    state.members[case.id] = rows
    return case


async def _run(state: SimpleNamespace, db: _Db, **kw: Any) -> dict[str, Any]:
    return await case_rescope_run.rescope(db, organization_id=ORG, now=NOW, clock=state.clock, **kw)  # type: ignore[arg-type]


def _three(world: SimpleNamespace) -> tuple[list[Any], Any]:
    declared = [
        _drift_case(world, [_host_signal("vpn.example.com")]),
        _drift_case(world, [_host_signal("mail.example.com")]),
    ]
    undeclared = _drift_case(world, [_host_signal("new.example.com")])
    return declared, undeclared


async def test_dry_run_counts_two_of_three_and_writes_nothing(drift_world: SimpleNamespace) -> None:
    declared, _ = _three(drift_world)
    db = _Db()
    out = await _run(drift_world, db, trigger_paths=["surface_drift"])
    assert out["would_close"] == 2 and out["kept_open"] == 1
    assert set(out["case_ids_closing"]) == {str(c.id) for c in declared}
    assert out["by_reason"] == {rescope.DECLARED: 2}
    assert out["kept_open_by_reason"] == {rescope.STILL_DRIFTING: 1}
    assert db.added == [] and db.rolled_back == 1 and not drift_world.cancelled
    assert all(c.state == "waiting_decision" for c in drift_world.cases)


async def test_the_real_run_resolves_two_not_relevant_cancels_gates_and_raises_resolved(
    drift_world: SimpleNamespace, no_case_data: None
) -> None:
    declared, undeclared = _three(drift_world)
    out = await _run(drift_world, _Db(), trigger_paths=["surface_drift"], dry_run=False)
    assert out["closed"] == 2 and out["gates_cancelled"] == 2
    for case in declared:
        assert case.state == "resolved" and case.resolution_kind == "not_relevant"
    assert undeclared.state == "waiting_decision"
    assert set(drift_world.cancelled) == {c.id for c in declared}
    assert [name for name, _d, _i in out["pending"].items] == ["ctem_case.resolved", "ctem_case.resolved"]
    released = {s.id for c in declared for m in drift_world.members[c.id] for s in [drift_world.signals[m.external_id]]}
    assert set(drift_world.released) == released


async def test_an_openaev_asset_case_closes_when_declared_and_holds_when_not(drift_world: SimpleNamespace) -> None:
    drift_world.declared = [_asset("LAPTOP-42")]
    closes = _drift_case(drift_world, [_asset_signal(assets=["LAPTOP-42"])])
    _drift_case(drift_world, [_asset_signal(assets=["unknown-box"])])
    out = await _run(drift_world, _Db(), case_ids=[c.id for c in drift_world.cases])
    assert out["case_ids_closing"] == [str(closes.id)]
    assert out["kept_open_by_reason"] == {rescope.STILL_DRIFTING: 1}


async def test_a_validation_plan_or_another_holding_member_keeps_the_case_open(drift_world: SimpleNamespace) -> None:
    _drift_case(drift_world, [_host_signal("vpn.example.com")], validation_plan=True)
    _drift_case(drift_world, [_host_signal("mail.example.com"), _host_signal("new.example.com")])
    _drift_case(drift_world, [_host_signal("vpn.example.com")], others=1)
    out = await _run(drift_world, _Db(), dry_run=False)
    assert out["closed"] == 0
    assert out["kept_open_by_reason"] == {rescope.VALIDATION_PLAN: 1, rescope.OTHER_MEMBER_HOLDS: 2}


async def test_by_path_reports_surface_drift_apart_from_stale_asset(drift_world: SimpleNamespace) -> None:
    from tests.test_ctem_case_rescope_4181 import _case

    _case(drift_world, [0])
    _three(drift_world)
    out = await _run(drift_world, _Db())
    assert out["by_path"] == {"stale_asset": 1, "surface_drift": 3}


async def test_the_per_case_form_decides_one_case(drift_world: SimpleNamespace) -> None:
    declared, _ = _three(drift_world)
    out = await _run(drift_world, _Db(), case_ids=[declared[0].id])
    assert out["matched"] == 1 and out["case_ids_closing"] == [str(declared[0].id)]


async def test_a_person_held_gate_gets_a_judged_close_proposed_never_made(drift_world: SimpleNamespace) -> None:
    # #4307's "no exposure fact" is a reading of the asset, not its source's record: still proposed (#4381).
    judged = _drift_case(drift_world, [_asset_signal(not_surface_drift=True, asset_category="Endpoint")])
    declared, _ = _three(drift_world)
    drift_world.gated.update({judged.id, declared[0].id})
    dry = await _run(drift_world, _Db())
    assert dry["would_close"] == 2 and dry["would_propose_close"] == 1 and drift_world.proposed == []
    assert dry["would_close_through_held_gate"] == 1
    out = await _run(drift_world, _Db(), dry_run=False, case_ids=[judged.id])
    assert out["closed"] == 0 and out["close_proposed"] == 1
    assert judged.state == "waiting_decision" and judged.id not in drift_world.cancelled
    assert [case_id for case_id, _r in drift_world.proposed] == [judged.id]
    assert rescope.NOT_SURFACE in drift_world.proposed[0][1]


@pytest.fixture
def no_case_data(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services.ctem.scoping import pending_events

    monkeypatch.setattr(pending_events, "case_data", lambda case: {"id": str(case.id)})
