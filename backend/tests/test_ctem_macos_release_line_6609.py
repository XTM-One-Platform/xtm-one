# SPDX-License-Identifier: Apache-2.0
"""A CVE on macOS is compared with the OS version of the devices, on the fix of its major number (#6609).

The gate read four-number Windows builds only: every Mac stayed ``version_not_verified``, below the fix or not.
"""

from __future__ import annotations

import uuid
from datetime import date
from types import SimpleNamespace
from typing import Any

import pytest

from app.integrations.providers.opencti import cve_reads
from app.services.ctem.assets import case_versions as versions
from app.services.ctem.assets import inventory_rows
from app.services.ctem.assets import primary_assets as pa
from app.services.ctem.scoping import scope_gate as gate
from app.services.inventory import platform_import, sync, systems
from app.services.organization import profile as oc

TODAY = date(2026, 12, 25)
CVE = "CVE-2026-66090"
LAPTOPS = "Employee laptops"
FIXES = ["26.7.2", "27.2", "15.8.4"]
CPE = "cpe:2.3:o:apple:macos:*:*:*:*:*:*:*:*"
BELOW = ["26.7.1", "26.5.2", "27.0.1 (26A434)", "27.0 (26A428)", "15.8.3", "26.7 (25G56)", "Tahoe 26.5"]
FIXED = ["26.7.2", "27.2", "27.2.1", "27.3", "26.7.2 (25G81)", "Tahoe 26.8"]
UNKNOWN = ["14.7", "Tahoe 26.7", "unknown"]


def _mac(name: str, *reported: str, findings: tuple[str, ...] = ()) -> pa.Reacher:
    """A Mac as ``load_index`` builds it from one record per source."""
    asset = uuid.uuid4()
    records = [
        (uuid.uuid4(), asset, name, f"{name}-{n}", {"os_family": "macOS", "os_version": version}, "host")
        for n, version in enumerate(reported or ("",))
    ]
    link = (pa.Link(pa.primary_asset_key(LAPTOPS), "rule", ("used_by",)), "asset_group", "All Macs")
    by_asset, _ids = pa._reachers_of_records(records, {records[0][0]: [link]})
    reacher = by_asset[asset]
    if findings:
        reacher.cve_versions = {CVE: set(findings)}
    return reacher


def _index(*macs: pa.Reacher) -> pa.PrimaryAssetIndex:
    return pa.PrimaryAssetIndex(loaded=True, reachers=list(macs))


def _profile(**policy: Any) -> oc.OrganizationProfile:
    return oc.parse_profile(
        {
            "primary_assets": [{"name": LAPTOPS, "criticality": "high"}],
            "prioritization_policy": {"min_primary_asset_criticality": "medium", **policy},
        }
    )


def _facts(software: list[str] | None = None, *, evidence: dict[str, Any] | None = None, **kw: Any) -> gate.SignalFacts:
    if "cve_fixes" not in kw and evidence is None:
        kw |= {"cve_fixes": tuple(FIXES), "cve_product_fixes": tuple(("macOS", f) for f in FIXES)}
    return gate.SignalFacts(
        trigger_path="new_vulnerability",
        lens="world",
        subject_kind="vulnerability",
        subject_ref=CVE,
        source_provider="opencti",
        evidence={"software": software or ["macOS"], "cvss": 5.5, **(evidence or {})},
        cve_fix_source="opencti_remediates" if kw.get("cve_fixes") else "",
        fix_lookup="read",
        **kw,
    )


def _decide(facts: gate.SignalFacts, *macs: pa.Reacher, **policy: Any) -> gate.Decision:
    return gate.decide(_profile(**policy), facts, primary_assets=_index(*macs), today=TODAY)


# 1 to 4. The versions, on the bare family and on its CPE ---------------------------------------


@pytest.mark.parametrize("ref", ["macOS", CPE])
@pytest.mark.parametrize("version", BELOW)
def test_a_version_below_the_fix_of_its_major_is_verified(ref: str, version: str) -> None:
    (hop,) = _index(_mac("mac-1", version)).reach([ref], fixed_version=FIXES)
    assert (hop["version_verified"], hop["version_basis"], hop["version_not_affected"]) == (True, "below_fix", False)
    assert hop["family_only"] is False


@pytest.mark.parametrize("ref", ["macOS", CPE])
@pytest.mark.parametrize("version", FIXED)
def test_a_version_at_or_above_the_fix_is_not_affected(ref: str, version: str) -> None:
    index = _index(_mac("mac-1", version))
    (hop,) = index.reach([ref], fixed_version=FIXES)
    assert (hop["version_verified"], hop["version_not_affected"]) == (False, True)
    (row,) = index.totals([ref], fixed_version=FIXES).values()
    assert (row["assets"], row["not_affected"]) == (0, 1)
    decision = _decide(_facts([ref]), _mac("mac-1", version))
    assert (decision.outcome, decision.record["reason_code"]) == ("discarded", "version_not_affected")


@pytest.mark.parametrize("ref", ["macOS", CPE])
@pytest.mark.parametrize("version", UNKNOWN)
def test_a_version_no_fix_answers_for_stays_unknown(ref: str, version: str) -> None:
    (hop,) = _index(_mac("mac-1", version)).reach([ref], fixed_version=FIXES)
    assert (hop["version_verified"], hop["version_not_affected"]) == (False, False)
    decision = _decide(_facts([ref]), _mac("mac-1", version))
    assert (decision.outcome, decision.record["reason_code"]) == ("to_validate", "version_not_verified")


def test_macos_named_beside_its_cpe_is_still_compared() -> None:
    (hop,) = _index(_mac("mac-1", "26.5.2")).reach(["macOS", CPE], fixed_version=FIXES)
    assert hop["version_basis"] == "below_fix"


def test_a_complete_version_of_another_source_wins_over_the_named_form() -> None:
    (hop,) = _index(_mac("mac-1", "Tahoe 26.7", "26.7.2 (25G81)")).reach(["macOS"], fixed_version=FIXES)
    assert hop["version_not_affected"] is True
    (hop,) = _index(_mac("mac-1", "Tahoe 26.7", "26.7.1")).reach(["macOS"], fixed_version=FIXES)
    assert hop["version_basis"] == "below_fix"


def test_an_exact_affected_version_is_exact_until_its_line_is_fixed() -> None:
    exact = "cpe:2.3:o:apple:macos:26.5.2:*:*:*:*:*:*:*"
    assert _index(_mac("mac-1", "26.5.2")).reach([exact])[0]["version_basis"] == "exact"
    assert _index(_mac("mac-1", "26.5.2")).reach([exact], fixed_version=FIXES)[0]["version_basis"] == "below_fix"
    assert _index(_mac("mac-1", "26.7.2")).reach([exact], fixed_version=FIXES)[0]["version_not_affected"] is True


@pytest.mark.parametrize(
    ("product", "named"),
    [
        ("macOS", True),
        ("Apple macOS 26.7.2", True),
        # #6750: a release name alone is a word like another (``Windows Defender``): nothing says it is a release.
        ("macOS Tahoe", False),
        ("macOS 0 (<27.2)", True),
        ("mac_os_x", True),
        (CPE, True),
        ("macOS Server", False),
        ("Safari for macOS", False),
        ("iOS", False),
        ("cpe:2.3:a:apple:safari:*:*:*:*:*:macos:*:*", False),
        ("", False),
    ],
)
def test_only_macos_itself_is_macos(product: str, named: bool) -> None:
    assert (systems.family_of(product) == "macOS") is named


def test_an_older_minor_is_below_unless_the_fixes_show_two_lines() -> None:
    assert pa.below_fix(["10.15.6"], ["10.15.7"], ref="macOS")
    # #6750: nothing here shows 10.14 and 10.15 apart, so 10.14.6 is older than the fix.
    assert pa.below_fix(["10.14.6"], ["10.15.7"], ref="macOS")
    assert not pa.below_fix(["10.13.6"], ["10.14.7", "10.15.7"], ref="macOS")


# 5. An endpoint finding ------------------------------------------------------------------------


def test_an_endpoint_finding_verifies_a_mac_with_no_version() -> None:
    index = _index(_mac("mac-1", findings=("26.5.2",)))
    (hop,) = index.reach(["macOS"], fixed_version=FIXES, cves=[CVE])
    assert (hop["version_basis"], hop["family_only"]) == ("below_fix", False)
    (row,) = index.totals(["macOS"], fixed_version=FIXES, cves=[CVE]).values()
    assert row["assets"] == 1


def test_a_finding_on_a_cve_of_several_products_proves_no_macos_version() -> None:
    index = _index(_mac("mac-1", findings=("26.5.2",)))
    (hop,) = index.reach(["macOS", "Safari"], fixed_version=FIXES, cves=[CVE])
    assert hop["version_verified"] is False


def test_a_finding_never_overrides_a_mac_already_fixed() -> None:
    (hop,) = _index(_mac("mac-1", "26.7.2", findings=("26.5.2",))).reach(["macOS"], fixed_version=FIXES, cves=[CVE])
    assert (hop["version_verified"], hop["version_not_affected"]) == (False, True)


# 6. The counts, and a mix ----------------------------------------------------------------------


def test_the_reason_counts_every_device_the_family_reached() -> None:
    decision = _decide(_facts(), *(_mac(f"mac-{n}", "14.7") for n in range(131)))
    assert decision.record["reason_code"] == "version_not_verified"
    assert decision.record["reason_params"] == {"assets": 131}


def test_a_mix_of_fixed_and_unknown_macs_stays_not_verified() -> None:
    for macs in (("26.7.2", "14.7"), ("14.7", "26.7.2")):
        decision = _decide(_facts(), *(_mac(f"mac-{n}", v) for n, v in enumerate(macs)))
        assert decision.record["reason_code"] == "version_not_verified"
        assert decision.record["reason_params"] == {"assets": 1}
    decision = _decide(_facts(), _mac("mac-1", "26.7.2"), _mac("mac-2", "27.2"))
    assert decision.record["reason_code"] == "version_not_affected"
    assert decision.record["reason_params"] == {"assets": 2}


# 7. The case bars do not move ------------------------------------------------------------------


def test_a_verified_mac_below_the_score_bar_opens_no_case() -> None:
    decision = _decide(_facts(), _mac("mac-1", "26.5.2"), cvss_min=7.0)
    assert (decision.outcome, decision.record["reason_code"]) == ("watchlist", "score_below_policy")
    assert gate.VERSION_RULE >= 6609


def _macos_fixes(facts: gate.SignalFacts, software: list[str]) -> list[str]:
    return list(gate.flaw_versions(facts, software).of("macOS")[0])


# The product of a fix --------------------------------------------------------------------------


def _several(*fixes: tuple[str, str], **kw: Any) -> gate.SignalFacts:
    return _facts(["macOS", "iOS"], cve_fixes=tuple(v for _p, v in fixes), cve_product_fixes=fixes, **kw)


def test_an_ios_fix_on_the_same_major_never_reads_as_the_macos_one() -> None:
    facts = _several(("iOS", "26.7.3"), ("macOS", "26.7.2"))
    assert _decide(facts, _mac("mac-1", "26.7.2")).record["reason_code"] == "version_not_affected"
    assert _decide(facts, _mac("mac-1", "26.7.1")).record["reason_code"] != "version_not_verified"


def test_an_ios_fix_alone_gives_macos_no_fix() -> None:
    for version in ("26.5.2", "26.7.3"):
        facts = _several(("iOS", "26.7.3"))
        assert _decide(facts, _mac("mac-1", version)).record["reason_code"] == "version_not_verified"
    only_macos_named = _facts(cve_fixes=("26.7.3",), cve_product_fixes=(("iOS", "26.7.3"),))
    assert _macos_fixes(only_macos_named, ["macOS"]) == []


def test_a_fix_of_no_product_counts_only_when_macos_is_the_only_product() -> None:
    facts = _facts(cve_fixes=("26.7.2",))
    assert _macos_fixes(facts, ["macOS", CPE]) == ["26.7.2"]
    assert _macos_fixes(facts, ["macOS", "Safari"]) == []


def test_the_evidence_fixes_keep_their_product() -> None:
    by_product = _facts(evidence={"fixed_versions": {"iOS": "26.7.3", "macOS": ["26.7.2", "15.8.4"]}})
    assert _macos_fixes(by_product, ["macOS", "iOS"]) == ["26.7.2", "15.8.4"]
    listed = _facts(evidence={"fixed_versions": FIXES})
    assert _macos_fixes(listed, ["macOS"]) == FIXES and _macos_fixes(listed, ["macOS", "iOS"]) == []
    by_branch = _facts(evidence={"fixed_versions": {"26": "26.7.2"}})
    assert _macos_fixes(by_branch, ["macOS"]) == ["26.7.2"]


def test_the_macos_ranges_of_the_evidence_are_the_last_resort() -> None:
    ranges = ["iOS 0 (<26.7.3)", "macOS 26.0 (<26.7.2)", "macOS 0 (<27.2)", "macOS 27.0"]
    facts = _facts(["macOS", "iOS"], evidence={"software_versions": ranges})
    assert _macos_fixes(facts, ["macOS", "iOS"]) == ["26.7.2", "27.2"]
    decision = _decide(facts, _mac("mac-1", "26.7.2"))
    assert decision.record["reason_code"] == "version_not_affected"
    assert decision.record["reconcile"]["fixed_versions"] == ["26.7.2", "27.2"]
    assert decision.record["reconcile"]["fixed_version_source"] == "evidence"


async def test_the_fix_read_keeps_the_product_of_each_software(monkeypatch: pytest.MonkeyPatch) -> None:
    async def graphql(_client: Any, _url: str, _headers: Any, query: str, _variables: Any = None) -> Any:
        if "remediates" not in query:
            return {"vulnerabilities": {"edges": [{"node": {"id": "v1"}}]}}, None
        nodes = [{"from": {"name": n, "version": v}} for n, v in (("iOS", "26.7.3"), ("macOS", "26.7.2"), ("", "1.0"))]
        return {"stixCoreRelationships": {"edges": [{"node": n} for n in nodes]}}, None

    monkeypatch.setattr("app.integrations.providers.opencti._common._graphql", graphql)
    client: Any = None
    found = await cve_reads.read_cve_fixes(client, "https://octi", {}, [CVE])
    assert found == (
        ("26.7.3", "26.7.2", "1.0"),
        "opencti_remediates",
        (("iOS", "26.7.3"), ("macOS", "26.7.2")),
    )


# The case page and the gate agree --------------------------------------------------------------


@pytest.mark.parametrize("fixes", [FIXES, ["27.2"]])
def test_the_case_page_and_the_gate_agree_on_every_version(fixes: list[str]) -> None:
    resolver = inventory_rows.FixResolver(None, None, ["macOS"], lines=fixes, product="macOS")
    for version in [*BELOW, *FIXED, *UNKNOWN]:
        (hop,) = _index(_mac("mac-1", version)).reach(["macOS"], fixed_version=fixes)
        gate_says = (
            "below_fixed" if hop["version_verified"] else "fixed" if hop["version_not_affected"] else "not_comparable"
        )
        assert resolver.status(version, "macOS")[0] == gate_says, version


def test_the_version_functions_of_the_cpe_path_follow_the_same_line() -> None:
    for version in ("26.5.2", "27.0.1"):
        assert pa.version_basis("macOS", [version], CPE, fixed_version=FIXES) == "below_fix"
        assert pa.versions_not_affected([version], CPE, fixed_version=FIXES) is False
    assert pa.version_basis("macOS", ["14.7"], CPE, fixed_version=FIXES) == ""
    assert pa.versions_not_affected(["14.7"], CPE, fixed_version=FIXES) is False
    assert pa.versions_not_affected(["26.7.2"], CPE, fixed_version=FIXES) is True


def test_a_product_that_runs_on_macos_keeps_its_own_rule() -> None:
    resolver = inventory_rows.FixResolver(None, None, ["macOS"], lines=["27.2"], product="Google Chrome")
    assert resolver.status("26.5.2", "macOS")[0] == "below_fixed"


def test_a_named_version_is_placed_on_its_line() -> None:
    mac = {"asset_id": "m1", "os_version": "Tahoe 26.5"}
    assert versions.on_os_lines([mac], ["26.7.2"]) == [mac] and versions.on_os_lines([mac], ["27.2"]) == []


# A Mac that updates is decided again ------------------------------------------------------------


def _plan(before: dict[str, Any] | None, after: dict[str, Any]) -> platform_import.ImportPlan:
    stored = {("intune", "d1"): {**before, "sync_id": ""}} if before else {}
    return platform_import.plan_record_import(
        "assets",
        "intune",
        platform_import.ReadResult(rows=[after], total=1),
        validate=lambda row: {"sync_id": "", **row},
        stored=stored,
        names={},
        source_rows=[],
        organization_id=uuid.uuid4(),
    )


def test_an_os_update_alone_rechecks_the_signals_of_that_os() -> None:
    old = {"name": "mac-1", "external_id": "d1", "os_family": "macOS", "os_version": "26.5.2"}
    updated = _plan(old, {**old, "os_version": "26.7.2"})
    assert sync.version_recheck_products(updated, {"software_changed": 0}) == ["macOS"]
    assert sync.version_recheck_products(_plan(None, old), {}) == ["macOS"]
    assert sync.version_recheck_products(_plan(old, old), {}) == []
    assert sync.version_recheck_products(_plan(old, {**old, "owner": "x"}), {}) == []
    failed = SimpleNamespace(error="boom", os_changed={"macOS"}, software={})
    assert sync.version_recheck_products(failed, {}) == []
    # The recheck finds the parked signal by either spelling, and the new version decides it.
    assert pa.ProductIndex(["macOS"]).any_match("macos") and pa.ProductIndex(["macOS"]).any_match(CPE)
    assert _decide(_facts(), _mac("mac-1", "26.5.2")).record["reason_code"] != "version_not_affected"
    assert _decide(_facts(), _mac("mac-1", "26.7.2")).record["reason_code"] == "version_not_affected"
