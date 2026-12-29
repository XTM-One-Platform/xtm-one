# SPDX-License-Identifier: Apache-2.0

"""#6750: how one version stands on a flaw, read from numbers and stated ranges alone."""

from datetime import date
from typing import Any

import pytest

from app.services import ctem_case_versions as case_versions
from app.services import ctem_primary_assets as pa
from app.services import ctem_scope_gate as gate
from app.services import ctem_version_verdict as versions
from app.services.ctem.assets import case_flaw
from app.services.organization import profile as oc


@pytest.mark.parametrize(
    ("version", "fixes", "gate", "case"),
    [
        # Between two patch numbers of one line, as near to one as to the other: the lower fix is no proof.
        ("6.0.1.0", ["6.0.2", "6.0", "5.5.2", "5.0.5"], versions.BELOW, versions.BELOW),
        ("6.0.0", ["6.0.2", "6.0", "5.5.2", "5.0.5"], versions.BELOW, versions.BELOW),
        ("7.7.1.62043", ["7.7.1.62043 without CU-500", "7.7.1.62043"], versions.BELOW, versions.BELOW),
        # Between two builds of one line: the fixes of two products, and the version does not say which it is.
        ("4.8.4900.0", ["4.8.4813.0", "4.8.9366.0"], versions.UNKNOWN, versions.UNKNOWN),
    ],
)
def test_a_version_between_two_fixes_of_its_line(version: str, fixes: list[str], gate: str, case: str) -> None:
    said = versions.verdict(version, fixes)
    assert said.status == versions.UNKNOWN
    assert versions.gate_reading(said, version, fixes) == gate
    assert versions.case_reading(said, version, fixes) == case


NETFX = ("4.8.4813.0", "4.8.9366.0")
NETFX_RANGES = ((".NET Framework 4.8 4.8.0", "<4.8.4813.0"), (".NET Framework 4.8.1 4.8.1", "<4.8.9366.0"))
WINDOWS = ("10.0.19045.5371", "10.0.26100.4000", "10.0.26200.9911")
WINDOWS_RANGES = (
    ("Windows 10 Version 22H2 10.0.19045.0", "<10.0.19045.5371"),
    ("Windows 11 Version 24H2 10.0.26100.0", "<10.0.26100.4000"),
    ("Windows 11 Version 25H2 10.0.26200.0", "<10.0.26200.9911"),
)
MACOS = ("15.8.4", "26.7.2", "27.2")
MACOS_RANGES = (("macOS 15.0", "<15.8.4"), ("macOS 26.0", "<26.7.2"), ("macOS 27.0", "<27.2"))
NGINX = ("1.30.4", "1.31.3")
GIT = ("2.45.4", "2.50.1")
NODE = ("22.20.1", "24.22.1")
NODE_RANGES = (("Node.js 22.0.0", "<22.20.1"), ("Node.js 24.0.0", "<24.22.1"))
OPENSSL = ("3.0.21", "3.4.6")
OPENSSL_RANGES = (("OpenSSL 3.0.0", "<3.0.21"), ("OpenSSL 3.4.0", "<3.4.6"))
CHROME = ("157.0.8103.50",)
CHROME_RANGES = (("Google Chrome 157.0.8103.50", "<157.0.8103.50"),)

BELOW, PASSED, UNKNOWN = "below_fixed", "fixed", "not_comparable"

#: One device, one flaw, one answer: the gate and the case read this list.
SHARED = [
    # A release name is no patch level: neither below nor fixed.
    (".NET Framework", "4.8.1.0", NETFX, NETFX_RANGES, UNKNOWN),
    (".NET Framework", "4.8.1.0", NETFX, (), UNKNOWN),
    (".NET Framework", "4.8.4700.0", NETFX, NETFX_RANGES, BELOW),
    (".NET Framework", "4.8.9366.0", NETFX, NETFX_RANGES, PASSED),
    ("Windows", "10.0.26200.9000", WINDOWS, WINDOWS_RANGES, BELOW),
    ("Windows", "10.0.26100.4000", WINDOWS, WINDOWS_RANGES, PASSED),
    ("Windows", "10.0.17763.9487", WINDOWS, WINDOWS_RANGES, UNKNOWN),
    ("macOS", "26.5.2", MACOS, MACOS_RANGES, BELOW),
    ("macOS", "26.7.2 (25G80)", MACOS, MACOS_RANGES, PASSED),
    ("macOS", "Tahoe 26.7", MACOS, MACOS_RANGES, UNKNOWN),
    ("nginx", "1.30.3", NGINX, (), BELOW),
    ("nginx", "1.30.4", NGINX, (), PASSED),
    ("Git", "2.45.1", GIT, (), BELOW),
    ("Git", "2.50.1", GIT, (), PASSED),
    ("Node.js", "24.22.0", NODE, NODE_RANGES, BELOW),
    ("Node.js", "24.23.0", NODE, NODE_RANGES, PASSED),
    ("Node.js", "26.15.0", NODE, NODE_RANGES, PASSED),
    ("OpenSSL", "3.0.20", OPENSSL, OPENSSL_RANGES, BELOW),
    ("OpenSSL", "3.4.6", OPENSSL, OPENSSL_RANGES, PASSED),
    ("Google Chrome", "157.0.8103.49", CHROME, CHROME_RANGES, BELOW),
    ("Google Chrome", "158.0.8200.10", CHROME, CHROME_RANGES, PASSED),
    ("Google Chrome", "158.0.8200.10", CHROME, (), UNKNOWN),
]


@pytest.mark.parametrize(("product", "version", "fixes", "ranges", "expected"), SHARED)
def test_the_gate_answers_the_shared_list(
    product: str, version: str, fixes: tuple[str, ...], ranges: tuple[tuple[str, str], ...], expected: str
) -> None:
    flaw = pa.FlawVersions(fixes, ranges=ranges)
    basis = pa.version_basis(product, {version}, product, fixed_version=flaw)
    cleared = pa.versions_not_affected({version}, product, fixed_version=flaw)
    if pa.is_family_word(product):
        # The device's own operating system is read on the version it reports, not on an installed row.
        system = pa.Reacher(name="d", keys={"d"}, products={}, os_family=product, os_builds={version})
        read = pa.family_build_basis(system, product, fixed_version=flaw)
        basis, cleared = read if read == "below_fix" else "", read == pa.BUILD_FIXED
    assert (bool(basis), cleared) == (expected == BELOW, expected == PASSED)


@pytest.mark.parametrize(("product", "version", "fixes", "ranges", "expected"), SHARED)
def test_the_case_answers_the_shared_list(
    product: str, version: str, fixes: tuple[str, ...], ranges: tuple[tuple[str, str], ...], expected: str
) -> None:
    status, _reason, _fix = case_versions.status_on_own_line(product, version, fixes, case_flaw.CaseFlaw(ranges))
    assert status == expected


#: The seven fixes one flaw of the issue holds, joined ones included.
JOINED = (
    "4.8.4813.0",
    "4.8.9366.0",
    "2.0.50727.9192",
    "2.0.50727.9077 AND 4.8.4813.0",
    "2.0.50727.9077 AND 4.7.4152.0",
    "2.0.50727.9192 AND 4.8.9366.0",
    "2.0.50727.8990 AND 4.7.4152.0",
)


@pytest.mark.parametrize(
    ("version", "expected"),
    [
        *((release, UNKNOWN) for release in ("4.8.1.0", "4.8.0.0", "4.8.1", "4.8", "4.7.2", "3.5.0.0")),
        ("4.7.4000.0", BELOW),
        ("4.8.4900.0", UNKNOWN),
        ("4.8.9366.0", PASSED),
    ],
)
def test_the_table_of_the_issue(version: str, expected: str) -> None:
    product = ".NET Framework"
    basis = pa.version_basis(product, {version}, product, fixed_version=JOINED)
    cleared = pa.versions_not_affected({version}, product, fixed_version=JOINED)
    assert (bool(basis), cleared) == (expected == BELOW, expected == PASSED)
    assert case_versions.status_on_own_line(product, version, JOINED)[0] == expected


@pytest.mark.parametrize(
    ("product", "version", "fixes", "ranges", "expected"), [r for r in SHARED if not pa.is_operating_system(r[0])]
)
def test_an_invented_name_gets_the_same_answers(
    product: str, version: str, fixes: tuple[str, ...], ranges: tuple[tuple[str, str], ...], expected: str
) -> None:
    # The proof that no product is recognised: only the numbers and the stated ranges are left.
    renamed = tuple((name.replace(product, "Zorbl Quux"), end) for name, end in ranges)
    test_the_gate_answers_the_shared_list("Zorbl Quux", version, fixes, renamed, expected)
    test_the_case_answers_the_shared_list("Zorbl Quux", version, fixes, renamed, expected)


def _decided(version: str, monkeypatch: pytest.MonkeyPatch) -> gate.Decision:
    monkeypatch.setattr(pa, "_platform_of_ref", lambda _ref: None)
    label, asset = "Microsoft .NET Framework", "Employee workstations"
    device = pa.Reacher(
        name="WS-01", keys={"ws-01"}, products={label.lower(): label}, versioned={label}, versions={label: {version}}
    )
    device.links.append((pa.Link(pa.primary_asset_key(asset), "rule", ("used_by",)), "asset", "WS-01"))
    evidence: dict[str, Any] = {"software": ["microsoft .net framework"], "cve": "CVE-2026-0001", "cvss": 8.8}
    facts = gate.SignalFacts(
        trigger_path="new_vulnerability",
        lens="world",
        subject_kind="vulnerability",
        subject_ref="CVE-2026-0001",
        source_provider="opencti",
        evidence=evidence,
        cve_fixes=JOINED,
        cve_fix_source=gate.FIX_SOURCE_REMEDIATES,
    )
    policy = {"min_primary_asset_criticality": "medium"}
    profile = oc.parse_profile(
        {"primary_assets": [{"name": asset, "criticality": "critical"}], "prioritization_policy": policy}
    )
    index = pa.PrimaryAssetIndex(loaded=True, reachers=[device])
    return gate.decide(profile, facts, primary_assets=index, today=date(2026, 12, 26))


@pytest.mark.parametrize("version", ["4.8.1.0", "4.8.0.0", "4.8", "4.7.2", "3.5.0.0", "4.8.4900.0"])
def test_an_unknown_version_waits_for_its_reading(version: str, monkeypatch: pytest.MonkeyPatch) -> None:
    decision = _decided(version, monkeypatch)
    assert (decision.outcome, decision.record["reason_code"]) == ("to_validate", "version_not_verified")
    assert not decision.record["reconcile"].get("version_not_affected")


def test_a_build_below_its_fix_is_verified(monkeypatch: pytest.MonkeyPatch) -> None:
    decision = _decided("4.7.4000.0", monkeypatch)
    assert decision.record["reason_code"] not in {"version_not_verified", gate.VERSION_NOT_AFFECTED_CODE}
    assert decision.record["reconcile"]["primary_assets"][0]["version_verified"] is True
