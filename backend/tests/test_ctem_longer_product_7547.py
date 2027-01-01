# SPDX-License-Identifier: Apache-2.0

"""#7547: a longer product name is another product, never compared with the vulnerable product's fix."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from app.services.ctem.assets import (
    case_assets,
    case_gate_products,
    case_versions,
    inventory_rows,
    member_states,
    primary_assets,
    running_reads,
)
from app.services.ctem.assets import primary_assets as pa
from app.services.ctem.scoping import scope_gate as gate

EDGE, EDGE_FIX = "Microsoft Edge", "157.0.4341.57"
ASSIST = "Microsoft Edge Game Assist"
WEBVIEW = "Microsoft Edge WebView2 Runtime"
STUDIO, STUDIO_FIX = "Microsoft Visual Studio", "17.14.10"
CODE = "Microsoft Visual Studio Code"
NOW = datetime(2027, 1, 20, 9, 0, tzinfo=UTC)


def _runs(installed: dict[str, str]) -> pa.Reacher:
    device = pa.Reacher(
        name="ws-1",
        keys={"ws-1"},
        products={pa._key(label): label for label in installed},
        versioned=set(installed),
        versions={label: {version} for label, version in installed.items()},
    )
    device.links.append((pa.Link("primary", "manual"), "asset", "ws-1"))
    return device


def _hop(refs: list[str], installed: dict[str, str], fix: pa.Fixes) -> dict[str, Any]:
    (hop,) = pa.PrimaryAssetIndex(loaded=True, reachers=[_runs(installed)]).reach(refs, fixed_version=fix)
    return hop


@pytest.mark.parametrize(
    ("ref", "fix", "installed"),
    [
        (EDGE, EDGE_FIX, {ASSIST: "1.0.4019.0"}),
        (EDGE, EDGE_FIX, {EDGE: "159.0.4402.78", ASSIST: "1.0.4019.0"}),
        (STUDIO, STUDIO_FIX, {CODE: "1.107.0"}),
        (STUDIO, STUDIO_FIX, {STUDIO: "17.14.12", CODE: "1.107.0"}),
    ],
)
def test_a_longer_product_is_never_below_the_fix(ref: str, fix: str, installed: dict[str, str]) -> None:
    assert pa.proven_rows(_runs(installed), ref, fixed_version=fix) == ("", [])
    hop = _hop([ref], installed, fix)
    assert (hop["version_verified"], hop["version_basis"]) == (False, None)
    # The name match stays visible, and cites the product itself when the device runs it.
    assert hop["software"] == next(iter(installed))


@pytest.mark.parametrize("version", ["1.0.9", "1.0.1"])
def test_a_longer_product_alone_proves_nothing_either_way(version: str) -> None:
    installed = {"Google Chrome Remote Desktop": version}
    assert not pa.running_version_not_affected(_runs(installed), "Google Chrome", fixed_version="1.0.5")
    hop = _hop(["Google Chrome"], installed, "1.0.5")
    assert (hop["version_verified"], hop["version_not_affected"]) == (False, False)


def test_the_product_below_its_fix_is_cited_beside_a_longer_one() -> None:
    below = {ASSIST: "1.0.4019.0", EDGE: "156.0.4314.58"}
    assert pa.proven_rows(_runs(below), EDGE, fixed_version=EDGE_FIX) == ("below_fix", [EDGE])


def test_a_fixed_product_beside_a_longer_one_no_source_names_is_not_cleared() -> None:
    """The runtime ships the browser's flaws under its numbering, and no source says whether it has this one."""
    hop = _hop([EDGE], {EDGE: "157.0.4341.60", WEBVIEW: "140.0.3485.66"}, EDGE_FIX)
    assert (hop["version_verified"], hop["version_not_affected"]) == (False, False)
    assert _hop([EDGE], {EDGE: "157.0.4341.60"}, EDGE_FIX)["version_not_affected"] is True


def test_a_product_with_no_version_read_is_never_not_affected_beside_a_longer_one() -> None:
    device = _runs({EDGE: "157.0.4341.60", ASSIST: "1.0.4019.0"})
    device.versioned.discard(EDGE)
    device.versions.pop(EDGE)
    assert not pa.running_version_not_affected(device, EDGE, fixed_version=EDGE_FIX)


@pytest.mark.parametrize("named", ["edge_webview2_runtime", WEBVIEW, "cpe:2.3:a:microsoft:edge_webview2_runtime:*"])
def test_a_longer_product_a_source_names_is_compared(named: str) -> None:
    device = _runs({WEBVIEW: "140.0.3485.66"})
    assert pa.proven_rows(device, EDGE, fixed_version=EDGE_FIX)[0] == ""
    flaw = pa.FlawVersions((EDGE_FIX,), software=(EDGE, named))
    assert pa.proven_rows(device, EDGE, fixed_version=flaw) == ("below_fix", [WEBVIEW])


def test_a_word_a_source_cut_from_a_name_names_no_longer_product() -> None:
    flaw = pa.FlawVersions((STUDIO_FIX,), software=(STUDIO, "Code"))
    assert pa.proven_rows(_runs({CODE: "1.107.0"}), STUDIO, fixed_version=flaw)[0] == ""


@pytest.mark.parametrize(
    "named",
    ["Microsoft Visual Studio Code Extensions", "cpe:2.3:a:microsoft:visual_studio_code_extensions:*:*:*:*:*:*:*:*"],
)
def test_a_source_naming_a_still_longer_product_does_not_name_this_one(named: str) -> None:
    flaw = pa.FlawVersions((STUDIO_FIX,), software=(STUDIO, named))
    assert pa.proven_rows(_runs({CODE: "1.107.0"}), STUDIO, fixed_version=flaw)[0] == ""


@pytest.mark.parametrize("named", ["Microsoft Edge WebView2", "Acme Soft Edge WebView2 Runtime"])
def test_a_source_name_differing_by_its_vendor_or_a_qualifier_is_the_same_product(named: str) -> None:
    assert "Edge WebView2 Runtime" in pa.NamedProducts([named])


def test_an_endpoint_finding_on_the_cve_still_verifies_beside_a_longer_product() -> None:
    """#5700: the source read that version for this very CVE on the device, whatever the installed label is."""
    device = _runs({ASSIST: "1.0.4019.0"})
    device.cve_versions["CVE-2027-0001"] = {"156.0.4314.58"}
    (hop,) = pa.PrimaryAssetIndex(loaded=True, reachers=[device]).reach(
        [EDGE], fixed_version=EDGE_FIX, cves=["CVE-2027-0001"]
    )
    assert (hop["version_verified"], hop["version_basis"]) == (True, "below_fix")


@pytest.mark.parametrize("profile_first", [True, False])
def test_a_longer_product_of_the_profile_is_not_named_by_the_flaw(profile_first: bool) -> None:
    flaw = pa.FlawVersions((STUDIO_FIX,), software=(STUDIO,))
    refs = [CODE, STUDIO] if profile_first else [STUDIO, CODE]
    hop = _hop(refs, {CODE: "1.107.0"}, flaw)
    assert (hop["version_verified"], hop["version_not_affected"]) == (False, False)


@pytest.mark.parametrize(
    ("ref", "label"),
    [
        ("Mozilla Firefox", "Mozilla Firefox (x64 en-US)"),
        ("Firefox", "Mozilla Firefox"),
        ("Firefox", "Mozilla Firefox 140.0.1 (x64 fr)"),
        ("Firefox", "Mozilla Firefox ESR"),
        ("Google Chrome", "Google Chrome for Linux"),
        ("Google Chrome", "google_chrome_for_linux"),
        ("Google Chrome", "Google LLC Google Chrome"),
        ("Microsoft Word", "Microsoft Office Word 2016"),
        ("Adobe Reader", "Adobe Acrobat Reader"),
        ("Microsoft Edge WebView2", "Microsoft Edge Beta WebView2 Runtime"),
        ("Google Chrome", "Google Chrome Beta"),
        ("Citrix Analytics", "Citrix Analytics 2.1"),
        ("Microsoft Edge", "Microsoft Edge (Chromium-based)"),
        ("Microsoft Edge (Chromium-based)", "Microsoft Edge"),
        ("Microsoft Visual Studio", "Visual Studio Professional 2022"),
        ("Microsoft Visual Studio", "Microsoft Visual Studio Community 2022 17.14.3"),
        ("Oracle VirtualBox", "Oracle VirtualBox 7.2.6 (x64)"),
        ("cpe:2.3:a:oracle:vm_virtualbox:*:*:*:*:*:*:*:*", "Oracle VirtualBox 7.2.6"),
        ("cpe:2.3:a:google:chrome:*:*:*:*:*:*:*:*", "Google Chrome 64-bit"),
        ("nginx", "NGINX Open Source"),
        ("Java", "Java 8 Update 381 (64-bit)"),
        ("OpenSSL", "OpenSSL 3.0.2h Light x86_64"),
        ("Acme Portal", "Acme Portal 2.4 Build 4143 - en-US"),
        ("Acme Portal", "Acme Portal R2 SP1 Service Pack 2"),
        ("Acme Portal", "Acme Portal 9f8e7d6c"),
        ("openssl", "openssl-libs"),
        ("MySQL", "MySQL Server 8.0"),
        ("asp.net_core", "Microsoft ASP.NET Core 7.0.7 - Shared Framework (x64)"),
    ],
)
def test_a_qualifier_makes_no_other_product(ref: str, label: str) -> None:
    assert pa.names_product(ref, label)
    assert not pa.another_product(ref, label)


@pytest.mark.parametrize(
    ("ref", "label"),
    [
        (EDGE, ASSIST),
        ("Edge", ASSIST),
        (EDGE, WEBVIEW),
        (EDGE, "Microsoft Edge Update 1.3.195.43"),
        ("cpe:2.3:a:microsoft:edge:*:*:*:*:*:*:*:*", ASSIST),
        (STUDIO, CODE),
        (STUDIO, "Microsoft Visual Studio 2010 Tools for Office"),
        ("Google Chrome", "Google Chrome Remote Desktop"),
        ("Acme Paint", "Acme Paint 3D"),
        ("Acme Portal", "Acme Portal for Acme Mail"),
        ("Acme Portal", "Acme Portal (Mail plugin)"),
        ("Microsoft Edge WebView2", "Microsoft Edge Game WebView2"),
        ("cpe:2.3:a:microsoft:edge_webview2:*:*:*:*:*:*:*:*", "Microsoft Edge Game WebView2"),
    ],
)
def test_other_product_words_make_another_product(ref: str, label: str) -> None:
    assert pa.another_product(ref, label)


def test_the_discards_are_decided_again_and_the_held_signals_are_not() -> None:
    """The rule only takes a verdict away: nothing held for want of one can change."""
    assert gate.VERSION_RULE >= 7547 > gate.HELD_VERSION_RULE


# The case side: a stored hop of the old rule.


def _decision(software: str, reference: str | None = EDGE, **reconcile: Any) -> dict[str, Any]:
    hop = {
        "asset": "ws-1",
        "software": software,
        "reference": reference,
        "version_verified": True,
        "version_basis": "below_fix",
    }
    return {"decided_at": NOW.isoformat(), "reconcile": {"primary_assets": [hop], **reconcile}}


def _row(product: str, version: str) -> dict[str, Any]:
    return {
        "name": "ws-1",
        "display": "ws-1",
        "asset_id": "a1",
        "vendor": "Microsoft Corporation",
        "product": product,
        "version": version,
        "sources": ["mdm"],
        "platform": "Windows",
        "last_seen": NOW,
        "raw_product": "",
    }


class _Db:
    def begin_nested(self) -> _Db:
        return self

    async def __aenter__(self) -> None:
        return None

    async def __aexit__(self, *_a: object) -> bool:
        return False


async def _device_entry(
    monkeypatch: pytest.MonkeyPatch,
    installed: dict[str, str],
    *decisions: dict[str, Any],
    named: tuple[str, ...] = (),
) -> dict[str, Any]:
    """The one device of an Edge case, read as the case page reads it: its fix map, then the gate's products."""
    rows = [_row(product, version) for product, version in installed.items()]

    async def lookup(_db: Any, _org: Any, names: list[str]) -> Any:
        return ({n: {"asset_id": "a1", "name": "ws-1"} for n in names}, {})

    async def asset_rows(_db: Any, _org: Any, labels: list[str], **_kw: Any) -> dict[str, list[dict[str, Any]]]:
        return {label: rows for label in labels}

    monkeypatch.setattr(case_assets, "lookup_names", lookup)
    monkeypatch.setattr(running_reads, "asset_rows", asset_rows)
    products: list[tuple[str, str | list[str]]] = [(EDGE, EDGE_FIX)]
    plan = case_versions.patch_read_plan(products, named)
    merged: dict[str, dict[str, Any]] = {}
    for label, fix in plan:
        read_rows = [r for r in rows if inventory_rows.row_matches(label, r)]
        states = inventory_rows.patch_product_states(label, fix, read_rows)
        case_versions._fold_product_states(merged, {}, label, states)
    read = await member_states.read_on_members(
        _Db(),  # type: ignore[arg-type]
        SimpleNamespace(id="c1", organization_id="o1"),
        case_gate_products.verified_products(decisions),
        names=["ws-1"],
        products=products,
        plan=[label for label, _fix in plan],
        seen=[e["asset_id"] for e in merged.values()],
    )
    for label, _fix, states in read:
        case_versions._fold_product_states(merged, {}, label, states)
    return merged["ws-1"]


@pytest.mark.asyncio
@pytest.mark.parametrize("reference", [EDGE, None])
@pytest.mark.parametrize(
    ("edge", "status"), [("157.0.4341.60", "fixed"), ("156.0.4314.58", "below_fixed"), (None, "not_comparable")]
)
async def test_a_stored_hop_on_a_longer_product_does_not_decide_the_device(
    monkeypatch: pytest.MonkeyPatch, reference: str | None, edge: str | None, status: str
) -> None:
    installed = {**({EDGE: edge} if edge else {}), ASSIST: "1.0.4019.0"}
    entry = await _device_entry(monkeypatch, installed, _decision(ASSIST, reference))
    assert entry["status"] == status and "affected_no_fix" not in entry
    # It stays listed; alone, the device is never said to be unaffected.
    assert f"{ASSIST} 1.0.4019.0" in entry["versions"]
    assert (entry.get("status_reason") == case_gate_products.FIX_NOT_KNOWN_FOR_PRODUCT) is (edge is None)


@pytest.mark.asyncio
async def test_a_longer_product_no_longer_found_does_not_hold_a_patched_device(monkeypatch: pytest.MonkeyPatch) -> None:
    entry = await _device_entry(monkeypatch, {EDGE: "157.0.4341.60"}, _decision(ASSIST))
    assert entry["status"] == "fixed"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("named", "reconcile"),
    [(("edge_webview2_runtime",), {}), ((), {"software_refs": ["edge_webview2_runtime"]})],
    ids=["signal", "decision"],
)
async def test_a_longer_product_a_finding_names_is_still_below_the_fix(
    monkeypatch: pytest.MonkeyPatch, named: tuple[str, ...], reconcile: dict[str, Any]
) -> None:
    installed = {EDGE: "157.0.4341.60", WEBVIEW: "140.0.3485.66"}
    entry = await _device_entry(monkeypatch, installed, _decision(WEBVIEW, **reconcile), named=named)
    assert entry["status"] == "below_fixed"


def test_a_stored_hop_on_a_longer_product_proves_nothing_affected() -> None:
    found = case_gate_products.verified_products([_decision(ASSIST), _decision(EDGE)])
    assert found.affected == {EDGE} and found.others == {ASSIST}
    named = case_gate_products.verified_products([_decision(WEBVIEW), _decision(EDGE, software_refs=[WEBVIEW])])
    assert named.affected == {EDGE, WEBVIEW} and not named.others


def test_the_fix_of_a_product_is_not_the_one_of_a_longer_name() -> None:
    edge = [(EDGE, EDGE_FIX)]
    assert case_gate_products.fix_of(ASSIST, True, edge) is None
    assert case_gate_products.fix_of(WEBVIEW, True, edge, named=["edge_webview2_runtime"]) == EDGE_FIX
    # The longer product has its own fix: that one applies.
    assert case_gate_products.fix_of(CODE, False, [(STUDIO, STUDIO_FIX), (CODE, "1.108")]) == "1.108"
    assert primary_assets.names_product(EDGE, ASSIST)
