# SPDX-License-Identifier: Apache-2.0

"""#5792: a name-only OS match is never recorded as a verified version.

An OS build is a release line of three numbers (``10.0.17763``): it is compared only with the CVE's fix
of the same line, as ``family_build_basis`` does for a bare family (#4282). A build on a line no fix names
and the reference does not name runs another release: not affected. A third-party label that mentions
the OS after ``for`` (``Dell Command | Update for Windows 10``) never names the OS, and its version is
never the OS release.
"""

from __future__ import annotations

import pytest

from app.services.ctem.assets import primary_assets as pa
from app.services.ctem.scoping import scope_gate as gate

ASSET = "Workstations"
REF_1809 = "Windows 10 Version 1809 10.0.17763.0"
OS_FIXES = ["10.0.14393.8000", "10.0.17763.7000", "10.0.20348.3000", "10.0.26100.4000"]


def _reacher(label: str, version: str | None) -> pa.Reacher:
    reacher = pa.Reacher(
        name="host-01",
        keys={"host-01"},
        products={pa._needle(label): label},
        versioned={label} if version else set(),
        versions={label: {version}} if version else {},
    )
    reacher.links.append((pa.Link(pa.primary_asset_key(ASSET), "rule", ("used_by",)), "asset_group", "All"))
    return reacher


def _reach(ref: str, label: str, version: str | None, fixes: list[str] = OS_FIXES) -> list[dict]:
    index = pa.PrimaryAssetIndex(loaded=True, reachers=[_reacher(label, version)])
    return index.reach([ref], fixed_version=fixes)


def test_a_build_on_another_release_line_is_not_affected() -> None:
    # Acceptance 1: Windows 10 22H2 (10.0.19045) is not the 1809 line, and no fix names its line.
    hits = _reach(REF_1809, "Windows 10", "10.0.19045.5371")
    assert len(hits) == 1
    assert hits[0]["version_verified"] is False
    assert hits[0]["version_basis"] is None
    assert hits[0]["version_not_affected"] is True


def test_a_build_below_the_fix_of_its_line_stays_below_fix() -> None:
    # Acceptance 2: unchanged.
    hits = _reach(REF_1809, "Windows 10", "10.0.17763.6000")
    assert len(hits) == 1
    assert hits[0]["version_verified"] is True
    assert hits[0]["version_basis"] == "below_fix"


def test_a_build_at_or_above_the_fix_of_its_line_is_not_affected() -> None:
    # Acceptance 3: unchanged.
    hits = _reach(REF_1809, "Windows 10", "10.0.17763.7100")
    assert len(hits) == 1
    assert hits[0]["version_verified"] is False
    assert hits[0]["version_not_affected"] is True


@pytest.mark.parametrize(
    ("installed", "affected"),
    [
        ("10.0.19045.5371", False),
        ("10.0.26300.1000", False),
        ("10.0.17763.6000", True),
        ("10.0.17763.7000", False),
        ("10.0.20348.2000", True),
    ],
)
def test_os_builds_are_compared_only_within_their_release_line(installed: str, affected: bool) -> None:
    assert pa.below_fix({installed}, OS_FIXES, ref="Windows Server") is affected


def test_the_range_stated_for_a_release_names_its_line() -> None:
    # #6750: the build of a release is read from the range its source states, never from a table of releases.
    release = "Windows 10 Version 1809"
    flaw = pa.FlawVersions(tuple(OS_FIXES), ranges=((f"{release} 10.0.17763.0", "<10.0.17763.7000"),))
    assert flaw.reading(release, "10.0.19045.5371") == "not_affected"
    assert flaw.reading(release, "10.0.17763.6000") == "below"
    assert pa.FlawVersions(tuple(OS_FIXES)).reading("Windows 10", "10.0.19045.5371") == "unknown"


def test_a_third_party_label_for_the_os_never_names_it() -> None:
    # Acceptance 4: a Windows 11 device reached through ``Dell Command | Update for Windows 10``.
    label = "Dell Command | Update for Windows 10"
    assert pa.names_product("Windows 10", label) is False
    assert pa.version_basis(label, {"5.4.0"}, "Windows 10", fixed_version=OS_FIXES) != "release_named"
    for hop in _reach("Windows 10", label, "5.4.0"):
        assert hop["version_verified"] is False
        assert hop["version_basis"] is None
        assert gate.name_only_hop(hop) is True


def test_the_release_number_is_part_of_an_os_product_name() -> None:
    assert pa.names_product("Windows 10", "Windows 10") is True
    assert pa.names_product("Windows 10", "Windows 11") is False
    assert pa.names_product("Windows 10 Version 1607", "Windows 10") is True


def test_application_versions_keep_the_branch_rule() -> None:
    # Acceptance 5: an application version keeps #2777 and #3044.
    assert pa.below_fix(["2.45.1"], ["2.45.4", "2.50.1"]) is True
    assert pa.version_basis("Google Chrome", {"5.0.1"}, "google chrome 6.0.425.0", fixed_version="120.0") == "below_fix"
    assert pa.version_basis("Microsoft SharePoint Server 2019", {"16.0.10337"}, "microsoft sharepoint server 2019") == (
        "release_named"
    )


def test_a_device_with_no_build_reported_stays_a_possible_exposure() -> None:
    # Acceptance 6: no version read is doubt, never not affected.
    hits = _reach(REF_1809, "Windows 10", None)
    assert len(hits) == 1
    assert hits[0]["version_not_affected"] is False
