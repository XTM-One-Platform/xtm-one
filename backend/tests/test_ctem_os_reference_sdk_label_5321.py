# SPDX-License-Identifier: Apache-2.0

"""#5321: an OS reference never names a software row through the dotted version of its title.

KEV CVEs on the OS ``windows 10`` reached Windows 11 laptops through their Intune row
``Windows Software Development Kit - Windows 10.0.19041.5609`` and opened P1 cases: the
reverse direction of a match read ``windows 10`` as a whole word of ``windows 10.0.19041``.
A name ending with a number is never closed by a dotted version, and an OS reference never
names a software row built for that OS (an SDK, a runtime, a redistributable).
"""

from __future__ import annotations

from app.services.ctem.assets import primary_assets as pa

SDK = "Windows Software Development Kit - Windows 10.0.19041.5609"
WINDOWS_10_CPE = "cpe:2.3:o:microsoft:windows_10:*:*:*:*:*:*:*:*"


def _device(name: str, products: dict[str, str]) -> pa.Reacher:
    reacher = pa.Reacher(
        name=name,
        keys={name.lower()},
        products={**products, "windows": "Windows"},
        os_family="Windows",
    )
    reacher.links.append(
        (pa.Link(pa.primary_asset_key("Employee workstations"), "rule", ("used_by",)), "asset_group", "All")
    )
    return reacher


def test_a_name_ending_with_a_number_is_never_closed_by_a_dotted_version() -> None:
    assert not pa.product_matches("windows 10", SDK, family_exact=False, ref_exact=False)
    assert not pa.product_matches(WINDOWS_10_CPE, SDK, family_exact=False, ref_exact=False)
    assert not pa.contains_name("windows 10", "windows 10.0.19041")
    assert pa.contains_name("windows 10", "windows 10 22h2")
    assert pa.contains_name("windows 10", "windows 10")
    assert pa.contains_name("windows 10", "windows 10. enterprise")
    assert pa.contains_name("nginx", "nginx.1")
    # A product reference keeps the plain rule: its version opens the label's own version.
    assert pa.contains_name("google chrome 120", "google chrome 120.0.1")
    assert pa.product_matches("Google Chrome 120", "Google Chrome 120.0.1", family_exact=False, ref_exact=False)


def test_a_name_and_its_version_as_separate_words_still_match() -> None:
    assert pa.product_matches("windows 10", "Windows 10 Enterprise 22H2", family_exact=False, ref_exact=False)
    assert pa.product_matches("windows 10", "Microsoft Windows 10", family_exact=False, ref_exact=False)
    assert pa.product_matches("python 3", "Python 3 3.12.1", family_exact=False, ref_exact=False)


def test_an_os_reference_never_names_a_software_row_built_for_that_os() -> None:
    assert pa.is_os_reference("windows 10")
    assert pa.is_os_reference("Microsoft Windows 11")
    assert not pa.is_os_reference("windows")
    assert not pa.is_os_reference("Microsoft Office")
    assert not pa.product_matches("windows 10", "Windows 10 SDK 10.1", family_exact=False, ref_exact=False)
    assert not pa.product_matches("windows 11", "Windows 11 Runtime", family_exact=False, ref_exact=False)
    assert pa.product_matches("windows app runtime", "Windows App Runtime 1.4", family_exact=False, ref_exact=False)


def test_a_windows_11_device_with_the_sdk_row_is_not_reached_by_a_windows_10_reference() -> None:
    laptop = _device("LAPTOP-W11", {"microsoft windows 11": "Microsoft Windows 11", SDK.lower(): SDK})
    index = pa.PrimaryAssetIndex(loaded=True, reachers=[laptop])
    assert index.reach(["windows 10"]) == []
    assert index.reach([WINDOWS_10_CPE]) == []


def test_a_windows_10_device_is_still_reached_through_its_os_row() -> None:
    desktop = _device("DESKTOP-W10", {"windows 10 enterprise 22h2": "Windows 10 Enterprise 22H2", SDK.lower(): SDK})
    index = pa.PrimaryAssetIndex(loaded=True, reachers=[desktop])
    assert [h["asset"] for h in index.reach(["windows 10"])] == ["DESKTOP-W10"]
