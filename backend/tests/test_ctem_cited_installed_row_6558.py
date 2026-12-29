# SPDX-License-Identifier: Apache-2.0

"""#6558: a hop cites the installed row its version verdict comes from, whatever the inventory order.

With several installed rows matching a CVE's software reference, the first one in inventory order was cited, and a
first row that did not carry the product (``Docker`` for ``docker_desktop``) stopped the version check of the row
that did: a silent ``version_not_verified``. The same held between the devices of one chain.
"""

from __future__ import annotations

from datetime import date
from typing import Any

import pytest

from app.services.ctem.assets import primary_assets as pa
from app.services.ctem.assets import stated_versions
from app.services.ctem.scoping import scope_gate as gate
from app.services.organization import profile as oc

TODAY = date(2026, 12, 23)
WORKSTATIONS = "Employee workstations"
DOCKER_CPE = "cpe:2.3:a:docker:docker_desktop:*:*:*:*:*:*:*:*"
VEEAM_CPE = "cpe:2.3:a:veeam:veeam_service_provider_console:*:*:*:*:*:*:*:*"
CVE = "CVE-2026-655801"
ASPNET = "asp.net_core"
ASPNET_7 = ("Microsoft ASP.NET Core 7.0.7 - Shared Framework (x64)", "7.0.7")
ASPNET_8 = ("Microsoft ASP.NET Core 8.0.34 - Shared Framework (x64)", "8.0.34")

Row = tuple[str, str]


@pytest.fixture(autouse=True)
def _no_platform(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pa, "_platform_of_ref", lambda _ref: None)


def _device(name: str, *rows: Row, through: str = "Laptops") -> pa.Reacher:
    reacher = pa.Reacher(name=name, keys={name.lower()}, os_family="Windows")
    pa._add_installed({name: reacher}, [(name, None, label, version) for label, version in rows])
    reacher.links.append((pa.Link(pa.primary_asset_key(WORKSTATIONS), "rule", ("used_by",)), "asset_group", through))
    return reacher


def _hop(ref: str, *devices: pa.Reacher, **options: Any) -> dict[str, Any]:
    hits = pa.PrimaryAssetIndex(loaded=True, reachers=list(devices)).reach([ref], **options)
    assert len(hits) == 1
    return hits[0]


PAIRS = [
    pytest.param(DOCKER_CPE, "2.0", ("Docker Desktop", "1.0"), ("Docker", "1.0"), "cpe", id="docker"),
    pytest.param(
        "Visual Studio Code",
        "2.0",
        ("Microsoft Visual Studio Code", "1.0"),
        ("Code", "1.0"),
        "vendor_product",
        id="vscode",
    ),
    pytest.param(ASPNET, "7.0.12", ASPNET_7, ASPNET_8, None, id="aspnet"),
]


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize(("ref", "fix", "affected", "other", "match"), PAIRS)
def test_the_row_below_the_fix_is_cited_in_both_orders(
    ref: str, fix: str, affected: Row, other: Row, match: str | None, reverse: bool
) -> None:
    rows = [other, affected] if reverse else [affected, other]
    hop = _hop(ref, _device("LAPTOP-01", *rows), fixed_version=fix)
    assert hop["software"] == affected[0]
    assert hop["version_verified"] is True and hop["version_basis"] == "below_fix"
    assert match is None or hop["match"] == match


@pytest.mark.parametrize("reverse", [False, True])
def test_the_strongest_basis_names_the_row(reverse: bool) -> None:
    """The reference's own version over a version only below the fix."""
    rows = [("Acme Viewer Classic", "1.0"), ("Acme Viewer", "3.1")]
    device = _device("LAPTOP-01", *(rows[::-1] if reverse else rows))
    hop = _hop("Acme Viewer 3.1", device, fixed_version="4.0")
    assert hop["software"] == "Acme Viewer" and hop["version_basis"] == "exact"


@pytest.mark.parametrize("reverse", [False, True])
def test_two_devices_of_a_chain_cite_the_device_the_verdict_comes_from(reverse: bool) -> None:
    devices = [_device("LAPTOP-FIXED", ASPNET_8), _device("LAPTOP-AFFECTED", ASPNET_7)]
    hop = _hop(ASPNET, *(devices[::-1] if reverse else devices), fixed_version="7.0.12")
    assert hop["version_basis"] == "below_fix" and hop["version_not_affected"] is False
    assert (hop["asset"], hop["software"]) == ("LAPTOP-AFFECTED", ASPNET_7[0])


@pytest.mark.parametrize("reverse", [False, True])
def test_a_better_named_device_never_replaces_the_proven_one(reverse: bool) -> None:
    """A verified name match stays cited beside another device's unverified CPE match."""
    proven = _device("LAPTOP-AFFECTED", ("Firefox", "1.0"))
    fixed = _device("LAPTOP-FIXED", ("Mozilla Firefox", "3.0"))
    devices = [fixed, proven] if reverse else [proven, fixed]
    hop = _hop("cpe:2.3:a:mozilla:firefox:*:*:*:*:*:*:*:*", *devices, fixed_version="2.0")
    assert (hop["asset"], hop["software"], hop["match"]) == ("LAPTOP-AFFECTED", "Firefox", "name")
    assert hop["version_basis"] == "below_fix"


def test_a_chain_is_not_affected_only_when_every_device_is() -> None:
    fixed = _device("LAPTOP-FIXED", ASPNET_8)
    unknown = _device("LAPTOP-UNKNOWN", ("Microsoft ASP.NET Core", ""))
    # #6750: 8.0.34 is past the affected range; the fix 7.0.12 alone says nothing of the line 8.
    stated = pa.FlawVersions(("7.0.12",), ranges=(("ASP.NET Core 7.0", "<7.0.12"),))
    assert _hop(ASPNET, fixed, fixed_version="7.0.12")["version_not_affected"] is False
    assert _hop(ASPNET, fixed, fixed_version=stated)["version_not_affected"] is True
    for devices in ([fixed, unknown], [unknown, fixed]):
        assert _hop(ASPNET, *devices, fixed_version=stated)["version_not_affected"] is False


@pytest.mark.parametrize("reverse", [False, True])
def test_a_fixed_row_beside_one_that_does_not_carry_the_product_is_not_closed(reverse: bool) -> None:
    """#5238 kept: one label that proves nothing about the product keeps the reach unverified, never not affected."""
    rows = [("Docker", "1.0"), ("Docker Desktop", "3.0")]
    hop = _hop(DOCKER_CPE, _device("LAPTOP-01", *(rows[::-1] if reverse else rows)), fixed_version="2.0")
    assert hop["software"] == "Docker Desktop"
    assert hop["version_verified"] is False and hop["version_not_affected"] is False


def test_the_console_app_alone_stays_an_unverified_name_hop() -> None:
    hop = _hop(VEEAM_CPE, _device("MAC-01", ("Console", "1.1")), fixed_version="9.3")
    assert (hop["software"], hop["match"], hop["version_verified"]) == ("Console", "name", False)


@pytest.mark.parametrize("reverse", [False, True])
def test_with_no_fix_known_the_row_at_the_signal_version_is_cited_never_proven(reverse: bool) -> None:
    device = _device("LAPTOP-01", *([ASPNET_7, ASPNET_8] if reverse else [ASPNET_8, ASPNET_7]))
    hop = _hop(ASPNET, device, running_versions=["7.0.7.0"])
    assert hop["software"] == ASPNET_7[0]
    assert hop["version_verified"] is False and hop["version_basis"] is None


def test_with_no_fix_known_the_row_at_the_endpoint_finding_version_is_cited() -> None:
    device = _device("LAPTOP-01", ASPNET_8, ASPNET_7)
    device.cve_versions[CVE] = {"7.0.7.0"}
    hop = _hop(ASPNET, device, cves=[CVE])
    assert hop["software"] == ASPNET_7[0] and hop["version_verified"] is False


def test_the_repository_check_still_reads_the_first_matching_label() -> None:
    """The label :func:`repository_reach_allowed` reads is unchanged, so the repositories reached are too."""
    device = _device("LAPTOP-01", ("Docker", "1.0"), ("Docker Desktop", "1.0"))
    assert pa.PrimaryAssetIndex(loaded=True, reachers=[device])._label(device, DOCKER_CPE) == "Docker"


def test_one_matching_row_is_never_ranked(monkeypatch: pytest.MonkeyPatch) -> None:
    """The hot path compares the signal's versions only when a device has several matching rows."""

    def _refuse(*_args: Any) -> bool:
        raise AssertionError("ranked a single row")

    monkeypatch.setattr(pa, "_same_version", _refuse)
    assert _hop(ASPNET, _device("LAPTOP-01", ASPNET_7), running_versions=["7.0.7"])["software"] == ASPNET_7[0]


def _decide(evidence: dict[str, Any], *devices: pa.Reacher) -> gate.Decision:
    profile = oc.parse_profile(
        {
            "primary_assets": [{"name": WORKSTATIONS, "criticality": "critical"}],
            "prioritization_policy": {"min_primary_asset_criticality": "medium"},
        }
    )
    facts = gate.SignalFacts(
        trigger_path="new_vulnerability",
        lens="world",
        subject_kind="vulnerability",
        subject_ref=CVE,
        source_provider="opencti",
        evidence={"cve": CVE, "cvss": 8.8, **evidence},
    )
    index = pa.PrimaryAssetIndex(loaded=True, reachers=list(devices))
    return gate.decide(profile, facts, today=TODAY, primary_assets=index)


@pytest.mark.parametrize("reverse", [False, True])
def test_the_gate_reads_the_proof_in_both_orders(reverse: bool) -> None:
    rows = [("Docker", "1.0"), ("Docker Desktop", "1.0")]
    device = _device("LAPTOP-01", *(rows[::-1] if reverse else rows))
    decision = _decide({"software": [DOCKER_CPE], "fixed_version": "2.0"}, device)
    assert decision.record["reason_code"] != "version_not_verified"
    assert decision.record["reconcile"]["primary_assets"][0]["software"] == "Docker Desktop"


def test_the_gate_cites_the_version_the_signal_states() -> None:
    evidence = {"software": [ASPNET], "installed_version": "7.0.7.0"}
    decision = _decide(evidence, _device("LAPTOP-01", ASPNET_8, ASPNET_7))
    hop = decision.record["reconcile"]["primary_assets"][0]
    assert hop["software"] == ASPNET_7[0] and hop["version_verified"] is False


def test_the_versions_a_signal_states_are_read_from_each_field_once() -> None:
    evidence = {
        "running_version": ["1.0", " 1.0 "],
        "installed_version": 2,
        "fixes": [{"product": "x", "running_versions": ["3.0", "1.0"]}, "no entry", {"product": "y"}],
    }
    assert stated_versions.evidence_running_versions(evidence) == ["1.0", "2", "3.0"]
    assert stated_versions.evidence_running_versions(None) == []


def test_the_rule_is_bumped_so_the_held_backlog_is_decided_again() -> None:
    assert gate.VERSION_RULE >= 6558
