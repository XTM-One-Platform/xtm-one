# SPDX-License-Identifier: Apache-2.0

"""#6750: one table of operating system names, one rule for every system, and what a version leaves out is unknown."""

import pytest

from app.services.ctem.assets import case_gate_products as gate_products
from app.services.ctem.assets import case_versions as versions
from app.services.ctem.assets import inventory_rows
from app.services.ctem.assets import primary_assets as assets
from app.services.ctem.assets.fixed_version import platform_of_software
from app.services.inventory import systems


@pytest.mark.parametrize(
    ("name", "family", "release", "server"),
    [
        ("Windows", "Windows", "", False),
        ("windows_11", "Windows", "11", False),
        ("Microsoft Windows 10 Version 22H2 for x64-based Systems", "Windows", "10", False),
        ("Windows Server 2012 R2", "Windows", "2012 r2", True),
        ("Windows Server 2025 (Server Core installation)", "Windows", "2025", True),
        ("Apple macOS 26.5", "macOS", "26.5", False),
        ("mac_os_x", "macOS", "", False),
        ("cpe:2.3:o:apple:iphone_os:*:*:*:*:*:*:*:*", "iOS", "", False),
        ("Google Android", "Android", "", False),
    ],
)
def test_a_name_says_its_system_and_release(name: str, family: str, release: str, server: bool) -> None:
    said = systems.named(name)
    assert said is not None
    assert (said.family, said.release, said.server) == (family, release, server)


@pytest.mark.parametrize(
    "name",
    [
        "Windows Defender",
        "Windows Terminal",
        "macOS Server",
        "macOS Tahoe",
        "Cisco IOS",
        "ios",
        "iOS and iPadOS",
        "Linux Kernel",
        "cpe:2.3:o:cisco:ios:*:*:*:*:*:*:*:*",
        "cpe:2.3:a:apple:safari:*:*:*:*:*:*:*:*",
        "",
    ],
)
def test_any_other_word_names_another_product(name: str) -> None:
    assert systems.named(name) is None


def test_two_names_are_one_system_when_no_release_tells_them_apart() -> None:
    assert systems.same("Windows", "windows_11")
    assert systems.same("Windows 11", "Microsoft Windows 11 Version 24H2")
    assert not systems.same("Windows 11", "Windows 10")
    assert not systems.same("Windows 11", "Windows Server 11")
    assert not systems.same("macOS", "Windows")


def test_a_name_two_publishers_use_places_no_platform() -> None:
    # Apple's software for both devices is not the tablet's alone, so a phone still matches it.
    assert platform_of_software("iOS and iPadOS", None, None) is None
    assert assets.platform_compatible("iOS and iPadOS", "iOS")
    assert platform_of_software("Cisco IOS", None, None) is None


@pytest.mark.parametrize("reported", ["22H2", "1809", "10.0.26200"])
def test_a_version_without_its_revision_says_nothing_of_a_fix_on_builds(reported: str) -> None:
    flaw = assets.flaw_versions(["10.0.26200.9911"])
    assert assets._own_os_basis({reported}, "Windows", flaw) == ""
    assert assets._own_os_basis({"10.0.26200.9910"}, "Windows", flaw) == "below_fix"
    assert assets._own_os_basis({"10.0.26200.9911"}, "Windows", flaw) == assets.BUILD_FIXED


@pytest.mark.parametrize("system", ["Android", "ChromeOS", "macOS", "iPadOS"])
def test_the_fix_of_another_release_places_no_system(system: str) -> None:
    flaw = assets.flaw_versions(["15"])
    assert assets._own_os_basis({"14"}, system, flaw) == ""
    assert assets._own_os_basis({"24"}, system, flaw) == ""
    assert assets._own_os_basis({"15.1"}, system, flaw) == assets.BUILD_FIXED


def test_a_case_on_a_system_takes_the_rows_of_its_releases() -> None:
    assert inventory_rows.matches_case("macOS", "Apple", "macOS 26")
    assert inventory_rows.matches_case("Windows", "Microsoft", "Windows 11")
    assert not inventory_rows.matches_case("Windows", "Microsoft", "Windows Server 2022")
    assert not inventory_rows.matches_case("macOS", "Apple", "macOS Server")


def test_the_older_copy_that_decides_is_named_by_its_product() -> None:
    copy = {"version": "2.3"}
    state = {
        "seen": {"status": "below_fixed", "versions": ["2.3"], "second_copy": copy},
        "shown": "D1",
        "reading": None,
    }
    merged: dict = {}
    versions._fold_product_states(merged, {}, "Acme Portal", {"d1": state})
    assert merged["d1"]["second_copy"] == {"version": "2.3", "product": "Acme Portal"}
    assert merged["d1"]["versions"] == ["Acme Portal 2.3"]


def test_only_what_a_product_is_built_on_leaves_its_name() -> None:
    assert versions.plain_name("Microsoft Edge (Chromium-based)") == "Microsoft Edge"
    assert versions.plain_name("Accessibility (WordPress plugin)") == "Accessibility (WordPress plugin)"


@pytest.mark.parametrize(
    ("version", "packaged"),
    [
        ("1:9.2p1-2+deb12u3", True),
        ("3.0.7-28.el9_4", True),
        ("0.6.1ubuntu0.1", True),
        ("5.4+deb12u1", True),
        ("12.8.1.jre8", False),
        ("9.0.sp2", False),
        ("1.0beta1.2", False),
        ("387.v938a_ecb_f7fe9", False),
        ("4.1.119.Final", False),
        ("1.2.3", False),
    ],
)
def test_a_package_build_is_told_by_how_it_is_written(version: str, packaged: bool) -> None:
    assert gate_products.is_distribution_build(version) is packaged


def test_a_registry_name_is_no_library_prefix() -> None:
    assert {"python", "node", "golang", "ruby", "rust", "php"} <= assets.PACKAGE_PREFIXES
    assert not {"hex", "npm", "pypi"} & assets.PACKAGE_PREFIXES
