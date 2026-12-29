# SPDX-License-Identifier: Apache-2.0

"""#7110: a one-word software reference gives no version verdict on another product's label.

OpenCTI may name a product by the last word of its name (``CLI``, ``Workspace``). Every installed row holding that
word was compared with the fix of the unrelated product: ``version_verified`` below it (a false P1 case), and
``version_not_affected`` above it (a real exposure closed). The longer name the signal, a fix or a range gives decides.
"""

from __future__ import annotations

from datetime import date
from typing import Any

import pytest

from app.services.ctem.assets import primary_assets as pa
from app.services.ctem.scoping import scope_gate as gate
from app.services.organization import profile as oc

TODAY = date(2026, 12, 28)
WORKSTATIONS = "Employee workstations"
CVE = "CVE-2026-711001"
FULL = "OnlyOffice Workspace"
PACKAGE = "@react-native-community/cli"
ZOOM = "Zoom Workspace Aomhost"
CLIS = [("Podman CLI", "5.2.1"), ("GitHub CLI", "2.60.0"), ("Copilot CLI", "1.0.3")]

Row = tuple[str, str]


@pytest.fixture(autouse=True)
def _no_platform(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pa, "_platform_of_ref", lambda _ref: None)


def _device(name: str, *rows: Row) -> pa.Reacher:
    reacher = pa.Reacher(name=name, keys={name.lower()}, os_family="macOS")
    pa._add_installed({name: reacher}, [(name, None, label, version) for label, version in rows])
    reacher.links.append((pa.Link(pa.primary_asset_key(WORKSTATIONS), "rule", ("used_by",)), "asset_group", "Laptops"))
    return reacher


def _hop(software: list[str], *rows: Row, **options: Any) -> dict[str, Any]:
    """The one hop of a device running *rows*: a name-only match always reaches the gate."""
    hits = pa.PrimaryAssetIndex(loaded=True, reachers=[_device("MAC-01", *rows)]).reach(software, **options)
    assert len(hits) == 1
    return hits[0]


def _verdict(hop: dict[str, Any]) -> tuple[bool, str | None, bool]:
    return hop["version_verified"], hop["version_basis"], hop["version_not_affected"]


NO_VERDICT = (False, None, False)
BELOW = (True, "below_fix", False)
NOT_AFFECTED = (False, None, True)


@pytest.mark.parametrize("version", ["7.2.5", "13.1.0"])
@pytest.mark.parametrize(
    ("software", "fix"),
    [
        pytest.param(["Workspace", FULL], "12.9.0", id="signal"),
        pytest.param(["Workspace"], pa.FlawVersions(("12.9.0",), named=((FULL, "12.9.0"),)), id="fix"),
        pytest.param(["Workspace"], pa.FlawVersions(ranges=((FULL, "<12.9.0"),)), id="range"),
        pytest.param(["Workspace"], pa.FlawVersions(ranges=((f"{FULL} 12.0.0", "<12.9.0"),)), id="range-with-start"),
    ],
)
def test_another_product_is_neither_below_the_fix_nor_not_affected(software: list[str], fix: Any, version: str) -> None:
    hop = _hop(software, (ZOOM, version), fixed_version=fix)
    assert (hop["software"], hop["match"]) == (ZOOM, "name")
    assert _verdict(hop) == NO_VERDICT


@pytest.mark.parametrize("longer", [PACKAGE, "React Native Community CLI"])
@pytest.mark.parametrize("row", [*CLIS, ("GitHub CLI", "21.0.0")])
def test_a_package_or_a_long_title_is_a_longer_name_too(longer: str, row: Row) -> None:
    hop = _hop(["CLI", longer], row, fixed_version=["18.0.1", "19.1.2", "20.0.0"])
    assert (hop["software"], hop["match"]) == (row[0], "name")
    assert _verdict(hop) == NO_VERDICT


@pytest.mark.parametrize(
    "label",
    [
        "Firefox",
        "Firefox 120.0 (x64 en-US)",
        "Firefox x64",
        "Mozilla Firefox",
        "Mozilla Firefox (x64 en-US)",
        "Mozilla Firefox ESR",
    ],
)
@pytest.mark.parametrize(("version", "verdict"), [("120.0", BELOW), ("134.0", NOT_AFFECTED)])
@pytest.mark.parametrize(
    ("software", "fix"),
    [
        (["Firefox"], pa.FlawVersions(("133.0",), named=(("Mozilla Firefox", "133.0"),))),
        (["Firefox"], pa.FlawVersions(ranges=(("Mozilla Firefox", "<133.0"),))),
        (["Firefox", "mozilla-firefox"], "133.0"),
    ],
    ids=["fix", "range", "package"],
)
def test_the_product_itself_keeps_its_verdict(
    software: list[str], fix: Any, version: str, verdict: tuple[bool, str | None, bool], label: str
) -> None:
    """Its bare name, its full name, and either with an aside, a version or an architecture."""
    assert _verdict(_hop(software, (label, version), fixed_version=fix)) == verdict


def test_a_distribution_package_of_the_product_keeps_its_verdict() -> None:
    fix = pa.FlawVersions(ranges=(("Acme OpenSSL", "<3.0.21"),))
    assert _verdict(_hop(["OpenSSL"], ("openssl-libs", "3.0.7"), fixed_version=fix)) == BELOW


@pytest.mark.parametrize("label", ["Mozilla Firefox", "Firefox"])
def test_a_word_with_no_longer_name_still_verifies(label: str) -> None:
    """Nothing says which product it is: today's behaviour is kept."""
    assert _verdict(_hop(["Firefox"], (label, "120.0"), fixed_version="133.0")) == BELOW


@pytest.mark.parametrize("reverse", [False, True])
def test_the_row_of_the_product_is_the_one_compared(reverse: bool) -> None:
    rows = [("Workspace", "12.1.0"), (ZOOM, "7.2.5")]
    fix = pa.FlawVersions(ranges=((FULL, "<12.9.0"),))
    hop = _hop(["Workspace"], *(rows[::-1] if reverse else rows), fixed_version=fix)
    assert hop["software"] == "Workspace" and _verdict(hop) == BELOW


def test_a_fixed_row_beside_another_product_proves_nothing() -> None:
    fix = pa.FlawVersions(ranges=((FULL, "<12.9.0"),))
    assert _verdict(_hop(["Workspace"], ("Workspace", "13.0.0"), (ZOOM, "13.1.0"), fixed_version=fix)) == NO_VERDICT


def test_the_not_affected_proof_reads_the_longer_name_on_its_own_path() -> None:
    device = _device("MAC-01", ("GitHub CLI", "21.0.0"))
    longer = pa.longer_names(["CLI", PACKAGE], pa.flaw_versions("20.0.0"))["CLI"]
    assert pa.running_version_not_affected(device, "CLI", fixed_version="20.0.0")
    assert not pa.running_version_not_affected(device, "CLI", fixed_version="20.0.0", longer=longer)


def test_an_endpoint_finding_on_the_same_cve_still_verifies() -> None:
    """#5700: the source read the version for that CVE on that device, whatever the label is called."""
    device = _device("MAC-01", ("GitHub CLI", "2.60.0"))
    device.cve_versions[CVE] = {"19.0.0"}
    hits = pa.PrimaryAssetIndex(loaded=True, reachers=[device]).reach(
        ["CLI", PACKAGE], fixed_version="20.0.0", cves=[CVE]
    )
    assert _verdict(hits[0]) == BELOW


@pytest.mark.parametrize(
    ("software", "stated", "expected"),
    [
        (["CLI"], [], {}),
        (["CLI", "CLI Tools"], [], {}),
        (["Client", "Acme Client"], [], {}),
        (["Windows", "Microsoft Windows"], [], {}),
        (["cpe:2.3:a:mozilla:firefox:*:*:*:*:*:*:*:*", "Mozilla Firefox"], [], {}),
        # A plug-in built for a product is not a longer name of it.
        (["WordPress"], ["Acme Forms for WordPress"], {}),
        (["OpenSSL"], ["cpe:2.3:a:openssl:openssl:*:*:*:*:*:*:*:*"], {}),
        (
            ["Workspace"],
            ["cpe:2.3:a:onlyoffice:workspace:*:*:*:*:*:*:*:*"],
            {"Workspace": [{"onlyoffice", "workspace"}]},
        ),
        (["CLI", PACKAGE], [], {"CLI": [{"react", "native", "community", "cli"}]}),
    ],
)
def test_the_longer_names_of_a_reference(software: list[str], stated: list[str], expected: dict[str, Any]) -> None:
    flaw = pa.FlawVersions(ranges=tuple((name, "<2.0") for name in stated))
    longer = pa.longer_names(software, flaw)
    assert {ref: [set(words) for words in names] for ref, names in longer.items()} == expected


# ── the gate ───────────────────────────────────────────────────────────────


def _decide(evidence: dict[str, Any], *rows: Row, products: tuple[str, ...] = ()) -> gate.Decision:
    profile = oc.parse_profile(
        {
            "primary_assets": [{"name": WORKSTATIONS, "criticality": "critical"}],
            "prioritization_policy": {"min_primary_asset_criticality": "medium"},
            "software": [{"product": product} for product in products],
        }
    )
    facts = gate.SignalFacts(
        trigger_path="new_vulnerability",
        lens="world",
        subject_kind="vulnerability",
        subject_ref=CVE,
        source_provider="opencti",
        evidence={"cve": CVE, "cvss": 9.8, **evidence},
    )
    index = pa.PrimaryAssetIndex(loaded=True, reachers=[_device("MAC-01", *rows)])
    return gate.decide(profile, facts, today=TODAY, primary_assets=index)


@pytest.mark.parametrize("products", [(), ("Zoom Workspace",)], ids=["inventory", "profile"])
@pytest.mark.parametrize("version", ["7.2.5", "13.1.0"])
@pytest.mark.parametrize(
    "evidence",
    [
        {"software": ["Workspace", FULL], "fixed_version": "12.9.0"},
        {"software": ["Workspace"], "fixed_versions": {FULL: "12.9.0"}},
    ],
    ids=["signal", "fix"],
)
def test_the_gate_neither_opens_a_case_nor_closes_the_signal(
    evidence: dict[str, Any], version: str, products: tuple[str, ...]
) -> None:
    decision = _decide(evidence, (ZOOM, version), products=products)
    assert (decision.outcome, decision.record["reason_code"]) == ("to_validate", "version_not_verified")
    assert decision.record["version_rule"] == gate.VERSION_RULE >= 7110


def test_the_gate_still_opens_the_case_of_the_product() -> None:
    evidence = {"software": ["Firefox"], "fixed_versions": {"Mozilla Firefox": "133.0"}}
    decision = _decide(evidence, ("Mozilla Firefox", "120.0"))
    assert decision.outcome == "case"


def test_a_profile_product_the_signal_names_in_full_keeps_its_verdict() -> None:
    evidence = {"software": ["Workspace", PACKAGE, FULL], "fixed_version": "12.9.0"}
    decision = _decide(evidence, (f"{FULL} Server", "12.1.0"), products=(FULL,))
    assert decision.record["reconcile"]["primary_assets"][0]["version_verified"] is True
