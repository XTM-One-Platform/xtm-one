# SPDX-License-Identifier: Apache-2.0

"""#5777: a host subject is scoped on its own reach, and a host unseen past the stale threshold opens nothing.

A side finding of a patch case's CVE on host B (subject kind ``asset``, evidence naming no host) was scoped
on the reach of the CVE's product: every inventory device running it, so B was decided in scope on device A's
primary-asset chain. A host subject now narrows the reach like an evidence-named asset (#2701). And a host
its inventory source has not seen past ``attack_surface.stale_after_days`` is closed ``asset_not_seen``,
never a remediation decision for a person; it is decided again once its record is seen.
"""

from __future__ import annotations

import inspect
from datetime import date

import pytest

from app.models.ctem_signal import PARKED_WHERE, CtemSignal
from app.services.ctem.assets import primary_assets as pa
from app.services.ctem.scoping import scope_gate as gate
from app.services.ctem.scoping import scope_gate_store as store
from app.services.organization import profile as oc

TODAY = date(2026, 12, 16)
PRODUCT = "Acme Agent"
CVE = "CVE-2026-5777"
CRITICAL = "Trading floor"
MINOR = "Lab benches"


def _profile(*, b_seen: str = "2026-12-15T08:00:00Z", c_seen: str = "2026-11-06T08:00:00Z", **extra: object):
    return oc.parse_profile(
        {
            "primary_assets": [
                {"name": CRITICAL, "criticality": "critical"},
                {"name": MINOR, "criticality": "low"},
            ],
            "software": [{"product": PRODUCT}],
            "assets_exposure": [
                {"name": "host-a", "category": "host", "products": [PRODUCT], "last_seen": "2026-12-15T08:00:00Z"},
                {"name": "host-b", "category": "host", "products": [PRODUCT], "last_seen": b_seen},
                {
                    "name": "host-c",
                    "category": "host",
                    "products": [PRODUCT],
                    "last_seen": c_seen,
                    "source": "intune",
                    "device_id": "dev-c",
                },
                *extra.get("assets", []),  # type: ignore[misc]
            ],
            "prioritization_policy": {"min_primary_asset_criticality": "high"},
            "attack_surface": {"stale_after_days": 30},
        }
    )


def _reacher(name: str, primary_asset: str) -> pa.Reacher:
    reacher = pa.Reacher(name=name, keys={name}, products={PRODUCT.lower(): PRODUCT}, os_family="Windows")
    reacher.links.append((pa.Link(pa.primary_asset_key(primary_asset), "rule", ("used_by",)), "asset", name))
    return reacher


def _index() -> pa.PrimaryAssetIndex:
    return pa.PrimaryAssetIndex(
        loaded=True,
        reachers=[_reacher("host-a", CRITICAL), _reacher("host-b", MINOR), _reacher("host-c", MINOR)],
    )


def _side_finding(host: str, **evidence: object) -> gate.SignalFacts:
    return gate.SignalFacts(
        trigger_path="new_vulnerability",
        lens="internal",
        subject_kind="asset",
        subject_ref=host,
        source_provider="openaev",
        evidence={"cves": [CVE], "cves_from_case": True, **evidence},
        cve_software=(PRODUCT,),
    )


def _chain_assets(decision: gate.Decision) -> set[str]:
    return {h["asset"] for h in decision.record["reconcile"]["primary_assets"]}


def test_host_subject_without_evidence_hosts_is_scoped_on_its_own_chain() -> None:
    resolution = gate.resolve(_profile(), _side_finding("host-b"), _index())
    assert resolution.scope == gate.EVIDENCE_ASSETS_SCOPE
    assert {h["asset"] for h in resolution.primary_assets} == {"host-b"}
    assert [a.name for a in resolution.assets] == ["host-b"]
    decision = gate.decide(_profile(), _side_finding("host-b"), primary_assets=_index(), today=TODAY)
    assert _chain_assets(decision) == {"host-b"}
    assert decision.outcome == "watchlist"
    assert decision.record["reason_code"] == "primary_asset_below_policy"


def test_the_same_host_named_in_the_evidence_gets_the_same_verdict() -> None:
    bare = gate.decide(_profile(), _side_finding("host-b"), primary_assets=_index(), today=TODAY)
    named = gate.decide(_profile(), _side_finding("host-b", hostnames=["host-b"]), primary_assets=_index(), today=TODAY)
    assert (bare.outcome, bare.record["reason_code"]) == (named.outcome, named.record["reason_code"])
    assert _chain_assets(bare) == _chain_assets(named) == {"host-b"}


def test_a_host_on_a_critical_chain_stays_in_scope_on_its_own_chain() -> None:
    decision = gate.decide(_profile(), _side_finding("host-a"), primary_assets=_index(), today=TODAY)
    assert decision.outcome == "case"
    assert _chain_assets(decision) == {"host-a"}


def test_a_cve_subject_keeps_the_product_wide_reach() -> None:
    facts = gate.SignalFacts(
        trigger_path="new_vulnerability",
        lens="internal",
        subject_kind="vulnerability",
        subject_ref=CVE,
        source_provider="opencti",
        evidence={},
        cve_software=(PRODUCT,),
    )
    resolution = gate.resolve(_profile(), facts, _index())
    assert resolution.scope == ""
    assert {h["asset"] for h in resolution.primary_assets} == {"host-a", "host-b", "host-c"}


def test_stale_host_is_not_relevant_with_its_evidence() -> None:
    decision = gate.decide(_profile(), _side_finding("host-c"), primary_assets=_index(), today=TODAY)
    assert decision.outcome == "discarded"
    assert decision.record["reason_code"] == gate.ASSET_NOT_SEEN_CODE
    assert decision.record["reason_params"] == {
        "asset": "host-c",
        "source": "intune",
        "last_seen": "2026-11-06",
        "days": 40,
        "stale_after_days": 30,
    }


def test_fresh_host_is_decided_unchanged() -> None:
    profile = _profile(c_seen="2026-12-10T08:00:00Z")
    decision = gate.decide(profile, _side_finding("host-c"), primary_assets=_index(), today=TODAY)
    assert decision.record["reason_code"] != gate.ASSET_NOT_SEEN_CODE
    assert decision.record["reason_code"] == "primary_asset_below_policy"


@pytest.mark.parametrize(
    "c_seen",
    [pytest.param("", id="no-date"), pytest.param("not a date", id="unreadable")],
)
def test_a_host_with_no_readable_last_seen_is_never_called_stale(c_seen: str) -> None:
    decision = gate.decide(_profile(c_seen=c_seen), _side_finding("host-c"), primary_assets=_index(), today=TODAY)
    assert decision.record["reason_code"] != gate.ASSET_NOT_SEEN_CODE


def test_a_live_twin_with_the_same_device_id_keeps_the_host_live() -> None:
    twin = {
        "name": "HOST-C-DEFENDER",
        "category": "host",
        "source": "defender",
        "device_id": "DEV-C",
        "last_seen": "2026-12-14T08:00:00Z",
    }
    profile = _profile(assets=[twin])
    decision = gate.decide(profile, _side_finding("host-c"), primary_assets=_index(), today=TODAY)
    assert decision.record["reason_code"] != gate.ASSET_NOT_SEEN_CODE


def test_a_coverage_path_is_never_closed_as_unseen() -> None:
    facts = gate.SignalFacts(
        trigger_path="stale_asset",
        lens="internal",
        subject_kind="asset",
        subject_ref="host-c",
        source_provider="inventory",
        evidence={},
    )
    assert gate.unseen_subject(_profile(), facts, gate.resolve(_profile(), facts, _index()), TODAY) is None


def _row(state: str, reason_code: str | None) -> CtemSignal:
    return CtemSignal(state=state, decision={"reason_code": reason_code} if reason_code else {})


def test_an_asset_not_seen_discard_is_decided_again_on_sighting() -> None:
    assert store.asset_not_seen(_row("discarded", gate.ASSET_NOT_SEEN_CODE))
    assert store.re_decided_on_sighting(_row("discarded", gate.ASSET_NOT_SEEN_CODE))
    assert not store.re_decided_on_sighting(_row("discarded", store.DISMISSED_CODE))


def test_recheck_parked_selects_asset_not_seen_discards() -> None:
    assert f"'{gate.ASSET_NOT_SEEN_CODE}'" in PARKED_WHERE
    assert "PARKED_WHERE" in inspect.getsource(store.parked_owed)
