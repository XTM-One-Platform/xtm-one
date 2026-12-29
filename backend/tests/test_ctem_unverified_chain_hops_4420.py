"""Unverified rule-chain hops of a gate decision are never a case's affected assets (#4420).

A signal whose gate decision reaches a primary asset through ``rule`` links only, every hop
with ``version_verified`` false (an OpenAEV signal reaching a group of workstations), keeps
those hosts in its decision record as context (possible exposure). They are not the case's
assets, on every trigger path, so a case opened on it, or a patch case it is merged into,
lists none of them. A verified hop, a ``manual`` / ``opencrq`` link, or a host the evidence
names still is one. Read from the decision at each view build: no backfill.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

import pytest

from app.models.ctem_case import CtemCase, CtemCaseIssue
from app.services.ctem.assets.primary_assets import decision_assets, proven_hop
from app.services.ctem.assets.source_issue import SourceIssue
from app.services.ctem.reporting import cases_view as view_of

NOW = datetime.now(UTC)
HOSTS = [f"WKS-{n:02d}" for n in range(1, 10)]


def _hop(asset: str, *, source: str = "rule", verified: bool = False, match: str = "vendor_product") -> dict[str, Any]:
    return {
        "primary_asset_key": "employee workstations",
        "software": "Google Chrome",
        "reference": "Google Chrome",
        "version_verified": verified,
        "match": match,
        "asset": asset,
        "through": "Workstations",
        "through_kind": "asset_group",
        "source": source,
    }


def _decision(path: str, hops: list[dict[str, Any]], named: list[str] | None = None) -> dict[str, Any]:
    return {
        "inputs": {"trigger_path": path},
        "reconcile": {"assets": list(named or []), "primary_assets": hops[:3]},
        "scope": {
            "sources": [
                {
                    "from": "primary_asset",
                    "name": "Employee workstations",
                    "criticality": "high",
                    "basis": "inferred",
                    "chain": hops,
                    "chain_total": 186,
                }
            ]
        },
    }


def _case() -> CtemCase:
    return CtemCase(
        id=uuid.uuid4(),
        organization_id=uuid.uuid4(),
        vertical="cyber",
        title="Upgrade Google Chrome",
        remediation_kind="upgrade",
        keys=["upgrade:google-chrome"],
        pinned_issues=[],
        state="new",
        state_since=NOW,
        severity="P1",
    )


def _signal(external_id: str, decision: dict[str, Any]) -> SourceIssue:
    """The member ``ctem_cases_source.signal_member_issues`` builds from a stored decision."""
    return SourceIssue(
        source="signal", external_id=external_id, name="Chrome exposure", assets=tuple(decision_assets(decision))
    )


def _finding(external_id: str, assets: tuple[str, ...]) -> SourceIssue:
    return SourceIssue(source="opencti", external_id=external_id, name="CVE-2026-0001", assets=assets)


def _read(*issues: SourceIssue) -> dict[str, Any]:
    case = _case()
    rows = [CtemCaseIssue(case_id=case.id, source=i.source, external_id=i.external_id, open=True) for i in issues]
    view = view_of.ViewerView(
        issues={i.member_id: i for i in issues},
        open_ids={i.member_id for i in issues},
        signals={i.member_id for i in issues if i.source == "signal"},
    )
    rendered = view_of.hydrate(case, rows, [], view)
    assert rendered is not None
    return rendered


@pytest.mark.parametrize(
    "path", ["security_coverage_gap", "control_decay", "relevant_threat", "new_vulnerability", "exposed_service"]
)
def test_rule_only_unverified_hops_are_no_case_asset_on_any_path(path: str) -> None:
    hops = [_hop(h) for h in HOSTS]
    assert decision_assets(_decision(path, hops)) == []
    assert _read(_signal("s-1", _decision(path, hops)))["asset_count"] == 0


def test_merging_the_signal_into_a_patch_case_adds_none_of_its_chain_hosts() -> None:
    patch = _finding("f-1", ("SRV-01", "SRV-02"))
    before = _read(patch)["asset_count"]
    signal = _signal("s-1", _decision("security_coverage_gap", [_hop(h) for h in HOSTS]))
    assert signal.assets == ()
    assert _read(patch, signal)["asset_count"] == before == 2


def test_a_verified_hop_a_recorded_link_and_a_named_host_stay_affected_assets() -> None:
    hops = [
        _hop("WKS-01"),
        _hop("WKS-02", verified=True),
        _hop("WKS-03", source="manual"),
        _hop("WKS-04", source="opencrq"),
        _hop("WKS-05", match="name"),
    ]
    decision = _decision("security_coverage_gap", hops, named=["WKS-09"])
    assert decision_assets(decision) == ["WKS-09", "WKS-02", "WKS-03", "WKS-04"]
    assert _read(_signal("s-1", decision))["asset_count"] == 4


def test_proven_hop_reads_the_version_and_the_link_source() -> None:
    assert proven_hop(_hop("A", verified=True)) is True
    assert proven_hop(_hop("A", source="manual")) is True
    assert proven_hop(_hop("A")) is False
    assert proven_hop({"asset": "A", "source": "rule"}) is False
    assert proven_hop("A") is False and proven_hop(None) is False


def test_a_decision_recorded_before_the_fix_is_cleaned_on_its_next_read() -> None:
    # The stored record is read as is at each view build (#2635): no migration, no backfill.
    stored = _decision("security_coverage_gap", [_hop(h) for h in HOSTS], named=["SRV-01"])
    assert decision_assets(stored) == ["SRV-01"]
