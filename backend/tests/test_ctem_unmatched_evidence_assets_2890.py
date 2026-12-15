"""Evidence assets the inventory lacks are recorded and shown on the case (#2890).

A signal's evidence can name hosts the organization inventory does not hold (an EDR
sees a vulnerable host the inventory lacks). The reconcile records them as
``reconcile.unmatched_assets`` (one per stable key, the evidence's own spelling),
apart from the matched ``reconcile.assets``; the case lists them under
``assets_not_in_inventory`` without changing its matched asset count.
"""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime
from typing import Any

from app.models.ctem_case import CtemCase, CtemCaseIssue
from app.services import ctem_case_assets as case_assets
from app.services import ctem_cases as rules
from app.services import ctem_cases_view as view_of
from app.services import ctem_scope_gate as gate
from app.services.ctem_primary_assets import (decision_assets,
                                              decision_unmatched_assets,
                                              decision_unmatched_assets_more)
from app.services.organization.profile import AssetEntry, OrganizationProfile

NOW = datetime.now(UTC)


def _profile() -> OrganizationProfile:
    return OrganizationProfile(assets_exposure=[AssetEntry(name="A"), AssetEntry(name="B")])


def _facts(assets: list[str], **extra: Any) -> gate.SignalFacts:
    return gate.SignalFacts(
        trigger_path="new_vulnerability",
        lens="vulnerability",
        subject_kind="vulnerability",
        subject_ref="CVE-2026-1",
        source_provider="defender",
        source_external_id="defender-alert-9",
        evidence={"assets": assets, "cve": "CVE-2026-1", **extra},
    )


def test_resolve_keeps_one_unmatched_entry_per_stable_key_in_the_evidence_spelling() -> None:
    out = gate.resolve(_profile(), _facts(["A", "b", "ghost-1", "GHOST-1", "ghost-2"]))
    assert [a.name for a in out.assets] == ["A", "B"]
    assert out.unmatched_assets == ["ghost-1", "ghost-2"]


def test_the_decision_records_unmatched_assets_and_an_empty_list_when_every_asset_matches() -> None:
    record = gate.decide(_profile(), _facts(["A", "ghost-1"]), today=date(2026, 11, 28)).record
    assert record["reconcile"]["assets"] == ["A"]
    assert record["reconcile"]["unmatched_assets"] == ["ghost-1"]
    assert record["reconcile"]["unmatched_assets_more"] == 0
    # The subject ref and the source id are in keys, never in the unmatched list.
    assert "cve-2026-1" in record["reconcile"]["keys"]
    assert "defender-alert-9" in record["reconcile"]["keys"]
    full = gate.decide(_profile(), _facts(["A", "B"]), today=date(2026, 11, 28)).record
    assert full["reconcile"]["unmatched_assets"] == []


def test_a_capped_profile_records_no_unmatched_list_and_says_so() -> None:
    # Review P2: a host past the profile cap and linked to no primary asset is in none of the
    # sets resolve() reads, so absence cannot be told: the list is skipped and the record says so.
    capped = OrganizationProfile(assets_exposure=[AssetEntry(name=f"h-{i}") for i in range(gate.PROFILE_ASSET_CAP)])
    out = gate.resolve(capped, _facts(["h-0", "beyond-cap"]))
    assert [a.name for a in out.assets] == ["h-0"]
    assert out.unmatched_assets == []
    record = gate.decide(capped, _facts(["h-0", "beyond-cap"]), today=date(2026, 11, 28)).record
    assert record["reconcile"]["assets_capped"] is True
    assert record["reconcile"]["unmatched_assets_skipped"] is True
    assert record["reconcile"]["unmatched_assets"] == []
    uncapped = gate.decide(_profile(), _facts(["A", "ghost-1"]), today=date(2026, 11, 28)).record
    assert uncapped["reconcile"]["unmatched_assets_skipped"] is False


def test_the_record_caps_the_unmatched_list_and_counts_the_rest() -> None:
    hosts = [f"ghost-{i}" for i in range(gate.UNMATCHED_ASSETS_CAP + 3)]
    record = gate.decide(_profile(), _facts(hosts), today=date(2026, 11, 28)).record
    assert len(record["reconcile"]["unmatched_assets"]) == gate.UNMATCHED_ASSETS_CAP
    assert record["reconcile"]["unmatched_assets_more"] == 3


def test_decision_unmatched_assets_reads_the_record_apart_from_the_matched_assets() -> None:
    decision = {"reconcile": {"assets": ["A"], "unmatched_assets": ["ghost-1", "ghost-1", " ", 3]}}
    assert decision_unmatched_assets(decision) == ["ghost-1"]
    assert decision_assets(decision) == ["A"]
    assert decision_unmatched_assets({}) == [] and decision_unmatched_assets(None) == []
    assert decision_unmatched_assets({"reconcile": {"unmatched_assets": "x"}}) == []


def _case() -> CtemCase:
    return CtemCase(
        id=uuid.uuid4(),
        organization_id=uuid.uuid4(),
        vertical="cyber",
        title="Upgrade Acme Browser",
        remediation_kind="upgrade",
        keys=["upgrade:acme-browser"],
        pinned_issues=[],
        state="new",
        state_since=NOW,
        severity="P1",
    )


def _signal(external_id: str, decision: dict[str, Any]) -> rules.SourceIssue:
    return rules.SourceIssue(
        source="signal",
        external_id=external_id,
        name="CVE-2026-1",
        assets=tuple(decision_assets(decision)),
        assets_not_in_inventory=tuple(decision_unmatched_assets(decision)),
        assets_not_in_inventory_more=decision_unmatched_assets_more(decision),
    )


def _read(*issues: rules.SourceIssue) -> dict[str, Any]:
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


def test_a_case_lists_the_hosts_not_in_inventory_once_and_keeps_its_matched_count() -> None:
    first = _signal("s-1", {"reconcile": {"assets": ["A", "B"], "unmatched_assets": ["ghost-1", "ghost-2"]}})
    alone = _read(first)
    assert alone["asset_count"] == 2
    assert alone["assets_not_in_inventory"] == ["ghost-1", "ghost-2"]
    second = _signal("s-2", {"reconcile": {"assets": ["A"], "unmatched_assets": ["GHOST-1"]}})
    both = _read(first, second)
    assert both["asset_count"] == 2
    assert both["assets_not_in_inventory"] == ["ghost-1", "ghost-2"]
    row = next(r for r in both["issues"] if r["external_id"] == "s-1")
    assert row["assets_not_in_inventory"] == ["ghost-1", "ghost-2"]


def test_not_in_inventory_leaves_out_matched_and_restricted_rows() -> None:
    issues: list[dict[str, Any]] = [
        {"assets": ["srv-a"], "assets_not_in_inventory": ["SRV-A", "ghost-1"]},
        {"restricted": True, "assets_not_in_inventory": ["secret-host"]},
        {"assets_not_in_inventory": ["ghost-1", "ghost-2"]},
    ]
    assert case_assets.not_in_inventory(issues) == ["ghost-1", "ghost-2"]


def test_a_cached_view_round_trips_the_hosts_not_in_inventory() -> None:
    issue = _signal("s-1", {"reconcile": {"unmatched_assets": ["ghost-1"]}})
    assert view_of._issue_from_json(view_of._issue_json(issue)).assets_not_in_inventory == ("ghost-1",)
    legacy = view_of._issue_json(issue)
    legacy.pop("assets_not_in_inventory")
    assert view_of._issue_from_json(legacy).assets_not_in_inventory == ()
    capped = _signal("s-2", {"reconcile": {"unmatched_assets": ["ghost-1"], "unmatched_assets_more": 4}})
    assert view_of._issue_from_json(view_of._issue_json(capped)).assets_not_in_inventory_more == 4
    assert view_of._issue_from_json(legacy).assets_not_in_inventory_more == 0


def test_decision_unmatched_assets_more_reads_a_positive_count_only() -> None:
    assert decision_unmatched_assets_more({"reconcile": {"unmatched_assets_more": 7}}) == 7
    assert decision_unmatched_assets_more({"reconcile": {"unmatched_assets_more": -1}}) == 0
    assert decision_unmatched_assets_more({"reconcile": {"unmatched_assets_more": True}}) == 0
    assert decision_unmatched_assets_more({}) == 0 and decision_unmatched_assets_more(None) == 0


def test_sixty_hosts_list_fifty_and_count_ten_more_on_the_case() -> None:
    hosts = [f"ghost-{i:02d}" for i in range(60)]
    issue = _signal("s-1", {"reconcile": {"unmatched_assets": hosts}})
    read = _read(issue)
    assert len(read["assets_not_in_inventory"]) == case_assets.MAX_ATTACHED == 50
    assert read["more_assets_not_in_inventory"] == 10


def test_the_more_count_adds_each_visible_signals_past_cap_count() -> None:
    issues: list[dict[str, Any]] = [
        {"assets_not_in_inventory": ["ghost-1"], "assets_not_in_inventory_more": 3},
        {"restricted": True, "assets_not_in_inventory_more": 9},
        {"assets_not_in_inventory": ["ghost-2"]},
    ]
    assert case_assets.more_not_in_inventory(issues) == 3
    assert case_assets.more_not_in_inventory([]) == 0
    alone = _read(_signal("s-1", {"reconcile": {"unmatched_assets": ["ghost-1"]}}))
    assert alone["more_assets_not_in_inventory"] == 0
