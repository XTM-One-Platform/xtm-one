# SPDX-License-Identifier: Apache-2.0

"""#6075: a CPE met by one of its product words never compares a version.

``cpe:2.3:a:veeam:veeam_service_provider_console`` reached the macOS ``Console`` app (1.1, no vendor)
by its last product word, compared 1.1 with the fix 9.3 and recorded ``version_verified`` below the
fix: a P1 case on every macOS workstation. The hop is kept (case opening unchanged, #5309) but reads
name match, version unverified.
"""

from __future__ import annotations

from typing import Any

import pytest

from app.services.ctem.assets import primary_assets as pa
from app.services.ctem.scoping import scope_gate as gate

ASSET = "Workstations"
FIX = "9.3"
VEEAM_CPE = "cpe:2.3:a:veeam:veeam_service_provider_console:*:*:*:*:*:*:*:*"


def _reacher(label: str, version: str) -> pa.Reacher:
    reacher = pa.Reacher(
        name="mac-01",
        keys={"mac-01"},
        products={pa._needle(label): label},
        versioned={label},
        versions={label: {version}},
    )
    reacher.links.append((pa.Link(pa.primary_asset_key(ASSET), "rule", ("used_by",)), "asset_group", "macOS"))
    return reacher


def _reach(ref: str, label: str, version: str = "1.1", fix: str = FIX) -> list[dict[str, Any]]:
    index = pa.PrimaryAssetIndex(loaded=True, reachers=[_reacher(label, version)])
    return index.reach([ref], fixed_version=fix)


def test_the_console_app_is_a_name_hop_never_verified() -> None:
    hits = _reach(VEEAM_CPE, "Console")
    assert len(hits) == 1
    hop = hits[0]
    assert hop["match"] == "name"
    assert hop["version_verified"] is False
    assert hop["version_basis"] is None
    assert hop["version_not_affected"] is False
    assert gate.name_only_hop(hop) is True


def test_the_console_app_above_the_fix_is_never_proven_not_affected() -> None:
    hits = _reach(VEEAM_CPE, "Console", version="10.0")
    assert len(hits) == 1
    assert hits[0]["version_verified"] is False and hits[0]["version_not_affected"] is False


def test_the_sibling_cve_with_a_range_is_not_verified_either() -> None:
    """Second occurrence of #6075: the same CPE with a version range, fixed in a later 9.x."""
    ranged = "cpe:2.3:a:veeam:veeam_service_provider_console:9.2.1.33875:*:*:*:*:*:*:*"
    hits = _reach(ranged, "Console", fix="9.2.1.34000")
    for hop in hits:
        assert hop["version_verified"] is False and hop["version_basis"] is None


@pytest.mark.parametrize(
    ("ref", "label"),
    [
        ("cpe:2.3:a:solarwinds:solarwinds_platform_orion:*:*:*:*:*:*:*:*", "Orion"),
        ("cpe:2.3:a:acme:acme_suite_installer:*:*:*:*:*:*:*:*", "Installer"),
        ("cpe:2.3:a:ivanti:endpoint_manager_command_center:*:*:*:*:*:*:*:*", "Command Center"),
        (VEEAM_CPE, "Console"),
    ],
)
def test_one_product_word_of_a_multi_word_cpe_names_no_product(ref: str, label: str) -> None:
    assert pa.names_product(ref, label) is False
    for hop in _reach(ref, label):
        assert hop["version_verified"] is False
        assert hop["version_basis"] is None
        assert hop["version_not_affected"] is False


@pytest.mark.parametrize(
    ("ref", "label"),
    [
        (VEEAM_CPE, "Veeam Service Provider Console"),
        (VEEAM_CPE, "Service Provider Console"),
        ("cpe:2.3:a:mozilla:firefox:*:*:*:*:*:*:*:*", "Mozilla Firefox"),
        ("cpe:2.3:a:oracle:vm_virtualbox:*:*:*:*:*:*:*:*", "VirtualBox"),
        ("cpe:2.3:a:mozilla:firefox:*:*:*:*:*:*:*:*", "Firefox"),
        ("cpe:2.3:a:adobe:acrobat:*:*:*:*:*:*:*:*", "Acrobat"),
    ],
)
def test_a_label_carrying_the_cpe_product_names_it(ref: str, label: str) -> None:
    assert pa.names_product(ref, label) is True


def test_a_generic_single_word_cpe_product_names_no_label() -> None:
    assert pa.cpe_label_names_product("cpe:2.3:a:acme:agent:*:*:*:*:*:*:*:*", "Agent") is False


def test_a_single_word_cpe_product_without_its_vendor_still_verifies_below_the_fix() -> None:
    """Review of #6079: ``Firefox`` (no vendor) holds the whole product of ``mozilla:firefox``."""
    hits = _reach("cpe:2.3:a:mozilla:firefox:*:*:*:*:*:*:*:*", "Firefox", version="120.0", fix="121.0")
    assert len(hits) == 1
    assert hits[0]["version_verified"] is True and hits[0]["version_basis"] == "below_fix"


def test_the_full_vendor_and_product_label_still_verifies_below_the_fix() -> None:
    hits = _reach(VEEAM_CPE, "Veeam Service Provider Console", version="9.2")
    assert len(hits) == 1
    assert hits[0]["match"] == "cpe"
    assert hits[0]["version_verified"] is True and hits[0]["version_basis"] == "below_fix"


def test_an_endpoint_finding_still_verifies_a_name_hop() -> None:
    """#5700: the finding an endpoint source recorded on the same CVE and asset is not an installed row."""
    reacher = _reacher("Console", "1.1")
    reacher.cve_versions["CVE-2026-0001"] = {"9.1"}
    index = pa.PrimaryAssetIndex(loaded=True, reachers=[reacher])
    hits = index.reach([VEEAM_CPE], fixed_version=FIX, cves=["CVE-2026-0001"])
    assert len(hits) == 1
    assert hits[0]["match"] == "name" and hits[0]["version_basis"] == "below_fix"
