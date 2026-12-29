# SPDX-License-Identifier: Apache-2.0

"""#5309: a version verdict needs the reference's product name on the label, never one shared word.

A name match keeps opening cases wide (the matching rule is unchanged), but the installed version
of product A is never compared with the fix of product B: ``Automator`` (macOS) reached by
``Uncanny Automator`` (a WordPress plugin) reads name match, version unverified.
"""

from __future__ import annotations

import pytest

from app.services.ctem.assets import primary_assets as pa
from app.services.ctem.scoping import scope_gate as gate

ASSET = "Workstations"
FIX = "9.9.9"


def _reacher(label: str, version: str = "1.0.0") -> pa.Reacher:
    reacher = pa.Reacher(
        name="host-01",
        keys={"host-01"},
        products={pa._needle(label): label},
        versioned={label},
        versions={label: {version}},
    )
    reacher.links.append((pa.Link(pa.primary_asset_key(ASSET), "rule", ("used_by",)), "asset_group", "All"))
    return reacher


def _reach(ref: str, label: str, version: str = "1.0.0") -> list[dict]:
    index = pa.PrimaryAssetIndex(loaded=True, reachers=[_reacher(label, version)])
    return index.reach([ref], fixed_version=FIX)


@pytest.mark.parametrize(
    ("ref", "label"),
    [
        ("Uncanny Automator", "Automator"),
        ("invoice ninja", "ninja"),
        ("Podlove Podcast Publisher", "Podcast"),
        ("DualSafe Password", "Password"),
        ("mattn http-server", "http"),
    ],
)
def test_one_shared_word_never_names_the_product(ref: str, label: str) -> None:
    assert pa.names_product(ref, label) is False


@pytest.mark.parametrize(
    ("ref", "label"),
    [
        ("Uncanny Automator", "Automator"),
        ("invoice ninja", "ninja"),
        ("Podlove Podcast Publisher", "Podcast"),
        ("mattn http-server", "http"),
    ],
)
def test_a_one_word_match_keeps_the_hop_unverified(ref: str, label: str) -> None:
    hits = _reach(ref, label)
    for hop in hits:
        assert hop["version_verified"] is False
        assert hop["version_basis"] is None
        assert hop["version_not_affected"] is False
        assert hop["match"] == "name"
        # Case opening is not narrowed: the hop reads name-only, the scope gate's possible exposure.
        assert gate.name_only_hop(hop) is True


def test_the_automator_pair_still_opens_a_hop() -> None:
    hits = _reach("Uncanny Automator", "Automator")
    assert len(hits) == 1
    assert hits[0]["software"] == "Automator" and hits[0]["reference"] == "Uncanny Automator"


def test_a_one_word_match_at_or_above_the_fix_is_never_proven_not_affected() -> None:
    hits = _reach("Uncanny Automator", "Automator", version="10.0.0")
    assert len(hits) == 1
    assert hits[0]["version_verified"] is False and hits[0]["version_not_affected"] is False


@pytest.mark.parametrize(
    ("ref", "label"),
    [
        ("Firefox", "Mozilla Firefox"),
        ("Citrix Analytics", "Citrix Analytics 2.1"),
        ("Microsoft Office", "Office 2019"),
        ("Google Chrome", "Google Chrome 120"),
        # A CPE keeps the rules of #4212 (vm_virtualbox still verifies VirtualBox): not narrowed here.
        ("cpe:2.3:a:mozilla:firefox:*:*:*:*:*:*:*:*", "Mozilla Firefox"),
        ("cpe:2.3:a:oracle:vm_virtualbox:*:*:*:*:*:*:*:*", "VirtualBox"),
    ],
)
def test_the_product_name_on_the_label_names_it(ref: str, label: str) -> None:
    assert pa.names_product(ref, label) is True


@pytest.mark.parametrize(
    ("ref", "label"),
    [
        # Review of #5317: a label that opens a long title still names the product.
        ("Microsoft Edge (Chromium-based)", "Microsoft Edge"),
        ("Windows Server 2019 Standard Edition", "Windows Server 2019"),
        ("Microsoft Office 2019 for Mac", "Microsoft Office 2019"),
        ("Windows 10 Version 1607", "Windows 10"),
    ],
)
def test_a_label_that_opens_a_long_title_names_it(ref: str, label: str) -> None:
    assert pa.names_product(ref, label) is True


@pytest.mark.parametrize(
    ("ref", "label"),
    [
        ("Microsoft Windows Server 2019 Standard Edition", "Microsoft Windows"),
        ("Windows 10 Version 1607", "Windows 11"),
        ("Windows Server 2019 Standard Edition", "Windows Server 2022"),
        ("Teams Meeting Add-in for Microsoft Office", "Microsoft Office"),
    ],
)
def test_a_family_label_or_another_release_does_not_name_a_long_title(ref: str, label: str) -> None:
    assert pa.names_product(ref, label) is False


def test_a_label_that_opens_a_long_title_stays_verified_below_the_fix() -> None:
    hits = _reach("Microsoft Edge (Chromium-based)", "Microsoft Edge")
    assert len(hits) == 1
    assert hits[0]["version_verified"] is True and hits[0]["version_basis"] == "below_fix"


def test_a_vendor_and_one_word_product_on_a_bare_label_is_unverified() -> None:
    # No vendor list tells ``Google`` from ``Uncanny``: the bare product word stays a name match.
    assert pa.names_product("Google Chrome", "Chrome") is False


def test_an_exact_product_below_the_fix_stays_verified() -> None:
    hits = _reach("Firefox", "Mozilla Firefox")
    assert len(hits) == 1
    assert hits[0]["version_verified"] is True and hits[0]["version_basis"] == "below_fix"


def test_a_vendor_product_match_below_the_fix_stays_verified() -> None:
    hits = _reach("Citrix Analytics", "Citrix Analytics 2.1")
    assert len(hits) == 1
    assert hits[0]["version_verified"] is True and hits[0]["match"] == "vendor_product"
