# SPDX-License-Identifier: Apache-2.0
"""#6750: a .NET Framework release name says no patch level, and a build is compared with the fix of its own release."""

from __future__ import annotations

from datetime import date
from typing import Any

import pytest

from app.services import ctem_case_asset_table as table
from app.services import ctem_case_loop as loop
from app.services import ctem_case_versions as versions
from app.services import ctem_cases as cases
from app.services import ctem_fixed_version as fv
from app.services import ctem_primary_assets as pa
from app.services import ctem_scope_gate as gate
from app.services.organization import profile as oc

TODAY = date(2026, 12, 26)
CVE = "CVE-2026-675001"
LABEL = "Microsoft .NET Framework"
REF = "microsoft .net framework"
CPE_481 = "cpe:2.3:a:microsoft:.net_framework:4.8.1:*:*:*:*:*:*:*"
WORKSTATIONS = "Employee workstations"
JOINED = "2.0.50727.9192 AND 4.8.9366.0"
FIXES = [
    "4.8.4813.0",
    "4.8.9366.0",
    "2.0.50727.9192",
    "2.0.50727.9077 AND 4.8.4813.0",
    "2.0.50727.9077 AND 4.7.4152.0",
    JOINED,
    "2.0.50727.8990 AND 4.7.4152.0",
]
BELOW, FIXED, UNKNOWN = "below_fixed", "fixed", "not_comparable"
#: Every version one device reports, and what it proves.
DEVICES = [
    (("4.8.1.0",), UNKNOWN),
    (("4.8.0.0",), UNKNOWN),
    (("4.8",), UNKNOWN),
    (("4.7.2",), UNKNOWN),
    (("3.5.0.0",), UNKNOWN),
    (("4.7.4000.0",), BELOW),
    (("4.7.4152.0",), FIXED),
    (("4.8.4900.0",), FIXED),
    (("4.8.4000.0",), BELOW),
    (("4.8.9100.0",), BELOW),
    (("4.8.9366.0",), FIXED),
    # MSRC also writes the release before the build.
    (("4.8.1.9256.3",), BELOW),
    # On no known release, or between the fixes of two Windows releases: not known for certain.
    (("4.8.6000.0",), UNKNOWN),
    (("4.6.1590.0",), UNKNOWN),
    (("2.0.50727.9100",), UNKNOWN),
    (("2.0.50727.8000",), BELOW),
    # A release name says nothing beside a build of the same runtime; 3.5 runs beside 4.x.
    (("4.8.1.0", "4.8.9366.0"), FIXED),
    (("4.8.1.0", "4.8.9100.0"), BELOW),
    (("3.5.0.0", "4.8.9366.0"), UNKNOWN),
    (("2.0.50727.8000", "4.8.9366.0"), BELOW),
    (("2.0.50727.9192", "4.8.9366.0"), FIXED),
]


@pytest.fixture(autouse=True)
def _no_platform(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pa, "_platform_of_ref", lambda _ref: None)


def _device(rows: dict[str, tuple[str, ...]], *, found: tuple[str, ...] = ()) -> pa.Reacher:
    reacher = pa.Reacher(
        name="WS-01",
        keys={"ws-01"},
        products={label.lower(): label for label in rows},
        os_family="Windows",
        versioned={label for label, read in rows.items() if read},
        versions={label: set(read) for label, read in rows.items() if read},
        cve_versions={CVE: set(found)} if found else {},
    )
    reacher.links.append((pa.Link(pa.primary_asset_key(WORKSTATIONS), "rule", ("used_by",)), "asset", "WS-01"))
    return reacher


def _hop(device: pa.Reacher, ref: str = REF, fixes: Any = None, keys: list[str] | None = None) -> dict[str, Any]:
    index = pa.PrimaryAssetIndex(loaded=True, reachers=[device])
    (hop,) = index.reach([ref], keys, fixed_version=FIXES if fixes is None else fixes, cves=[CVE])
    return hop


def _read(hop: dict[str, Any]) -> str:
    return BELOW if hop["version_verified"] else FIXED if hop["version_not_affected"] else UNKNOWN


def _table(read: tuple[str, ...], fixes: Any) -> str | None:
    return table._status_of(LABEL, read, tuple(fixes) if isinstance(fixes, list) else fixes)[0]


def _inventory(read: tuple[str, ...], fixes: Any, *, single: bool = False) -> Any:
    rows = [
        {"name": "WS-01", "asset_id": "a1", "vendor": "microsoft", "product": ".NET Framework", "version": v}
        for v in read
    ]
    several = isinstance(fixes, list)
    seen = versions.versions_on_assets(
        rows,
        product_label=LABEL,
        fixed_version=None if several else fixes,
        fixed_lines=fixes if several else (),
        platform_neutral=True,
        one_reading=["a1"] if single else [],
    )
    return seen["ws-01"]["status"]


def _decide(device: pa.Reacher, **evidence: Any) -> gate.Decision:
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
        evidence={"software": [REF], "cve": CVE, "cvss": 8.8, "kev": True, **evidence},
        cve_fixes=tuple(FIXES),
        cve_product_fixes=tuple((LABEL, f) for f in FIXES),
        cve_fix_source="opencti_remediates",
        fix_lookup="read",
    )
    index = pa.PrimaryAssetIndex(loaded=True, reachers=[device])
    return gate.decide(profile, facts, primary_assets=index, today=TODAY)


@pytest.mark.parametrize(("read", "expected"), DEVICES)
def test_the_gate_and_the_case_read_a_device_the_same(read: tuple[str, ...], expected: str) -> None:
    assert _read(_hop(_device({LABEL: read}))) == expected
    assert _table(read, FIXES) == expected
    assert _inventory(read, FIXES) == expected
    assert _inventory(read, FIXES, single=True) == expected


@pytest.mark.parametrize(
    ("read", "expected"),
    [("4.8.9100.0", BELOW), ("4.8.1.0", UNKNOWN), ("4.8.9366.0", FIXED), ("2.0.50727.9100", BELOW), ("4.8", UNKNOWN)],
)
def test_one_joined_fix_alone_is_split(read: str, expected: str) -> None:
    assert versions.status_on_own_line(LABEL, read, [JOINED])[0] == expected
    assert _read(_hop(_device({LABEL: (read,)}), fixes=[JOINED])) == expected
    assert _table((read,), JOINED) == expected
    assert _inventory((read,), JOINED) == expected


def test_the_fix_shown_is_the_one_of_the_release() -> None:
    assert versions.status_on_own_line(LABEL, "4.8.4000.0", FIXES)[2] == "4.8.4813.0"
    assert versions.status_on_own_line(LABEL, "4.8.4900.0", FIXES)[2] == "4.8.4813.0"
    assert versions.status_on_own_line(LABEL, "4.8.1.0", FIXES)[2] is None
    assert versions.status_on_own_line(LABEL, "4.7.4000.0", ["2.0.50727.9077 AND 4.7.4152.0"])[2] == "4.7.4152.0"


@pytest.mark.parametrize(
    ("ref", "label"),
    [
        (f"{LABEL} 4.8.1", LABEL),
        (f"{LABEL} 4.8.1", f"{LABEL} 4.8.1"),
        (f"{LABEL} 4.8", LABEL),
        (f"{LABEL} 4.8.1 (<4.8.9366.0)", f"{LABEL} 4.8.1"),
    ],
)
def test_a_reference_naming_the_release_never_proves_the_patch_missing(ref: str, label: str) -> None:
    for version, expected in (("4.8.1.0", UNKNOWN), ("4.8.9366.0", FIXED), ("4.8.9100.0", BELOW)):
        assert _read(_hop(_device({label: (version,)}), ref)) == expected, (ref, label, version)


@pytest.mark.parametrize("label", [LABEL, f"{LABEL} 4.8.1"])
def test_nor_does_the_cpe_of_the_release(label: str) -> None:
    read = {v: pa.version_basis(label, {v}, CPE_481, fixed_version=FIXES) for v in ("4.8.1.0", "4.8.9366.0")}
    assert read == {"4.8.1.0": "", "4.8.9366.0": ""}
    assert pa.version_basis(label, {"4.8.9100.0"}, CPE_481, fixed_version=FIXES) == "below_fix"
    assert pa.versions_not_affected({"4.8.9366.0"}, CPE_481, fixed_version=FIXES)
    assert not pa.versions_not_affected({"4.8.1.0"}, CPE_481, fixed_version=FIXES)


def test_with_no_fix_known_the_release_named_is_still_the_affected_one() -> None:
    assert pa.version_basis(LABEL, {"4.8.1.0"}, f"{LABEL} 4.8.1", fixed_version=None) == "exact"
    # A range that ends on a build is a fix; a release name is then no proof.
    assert pa.version_basis(LABEL, {"4.8.1.0"}, f"{LABEL} < 4.8.9366.0") == ""
    assert pa.version_basis(LABEL, {"4.8.9100.0"}, f"{LABEL} < 4.8.9366.0") == "below_fix"


def test_two_rows_of_one_device_are_read_together() -> None:
    device = _device({LABEL: ("4.8.9366.0",), f"{LABEL} 4.8.1": ("4.8.1.0",)})
    assert _read(_hop(device)) == FIXED
    device = _device({LABEL: ("4.8.9100.0",), f"{LABEL} 4.8.1": ("4.8.1.0",)})
    assert _read(_hop(device)) == BELOW


@pytest.mark.parametrize("keys", [None, ["ws-01"]])
def test_a_finding_proves_with_a_build_only(keys: list[str] | None) -> None:
    rows: dict[str, tuple[str, ...]] = {LABEL: ()} if keys is None else {"Notepad": ("1.0",)}
    assert _read(_hop(_device(rows, found=("4.8.1.0",)), keys=keys)) == UNKNOWN
    assert _read(_hop(_device(rows, found=("4.8.9100.0",)), keys=keys)) == BELOW
    assert _read(_hop(_device(rows, found=("4.8.4900.0",)), keys=keys)) == UNKNOWN


def test_a_release_name_on_a_known_exploited_cve_opens_no_case() -> None:
    decision = _decide(_device({LABEL: ("4.8.1.0",)}))
    assert (decision.outcome, decision.record["reason_code"]) == ("to_validate", "version_not_verified")
    assert decision.record["version_rule"] == gate.VERSION_RULE >= 6750
    fixed = _decide(_device({LABEL: ("4.8.4900.0",)}))
    assert (fixed.outcome, fixed.record["reason_code"]) == ("discarded", gate.VERSION_NOT_AFFECTED_CODE)
    below = _decide(_device({LABEL: ("4.7.4000.0",)}))
    assert below.record["reason_code"] not in {"version_not_verified", gate.VERSION_NOT_AFFECTED_CODE}


def test_a_case_keeps_every_joined_fix_as_given() -> None:
    kept = loop.signal_fixes_of({"fixes": [{"product": LABEL, "fixed_version": f} for f in FIXES]})
    assert {e["fixed_version"] for e in kept} == set(FIXES)


def test_an_issue_is_not_settled_on_a_release_name() -> None:
    def issue(fixed: str) -> Any:
        return cases.SourceIssue(source="opencti", external_id="v1", name=CVE, product=LABEL, fixed_version=fixed)

    assert not cases.fixed_below_running(issue(JOINED), ["4.8.1.0"])
    assert not cases.fixed_below_running(issue(JOINED), ["4.8.9100.0"])
    assert cases.fixed_below_running(issue(JOINED), ["4.8.9366.0"])


@pytest.mark.parametrize(
    ("name", "own"),
    [
        (LABEL, True),
        ("microsoft .net_framework", True),
        (".NET Framework", True),
        (f"{LABEL} 3.5 AND 4.8 on Windows 10 Version 1809 for x64-based Systems", True),
        (CPE_481, True),
        ("cpe:2.3:a:microsoft:.net:8.0:*:*:*:*:*:*:*", False),
        (".NET 8.0", False),
        ("Microsoft .NET Framework 4.8 SDK", False),
        ("Microsoft .NET Framework 4.8.1 Targeting Pack", False),
        ("", False),
        (None, False),
    ],
)
def test_the_rule_is_for_net_framework_alone(name: str | None, own: bool) -> None:
    assert fv.names_net_framework(name) is own


def test_any_other_product_keeps_its_comparison() -> None:
    assert pa.version_basis("nginx", {"1.27.0"}, "nginx", fixed_version="1.27.1") == "below_fix"
    assert versions.status_on_own_line("nginx", "1.27.0", ["1.27.1"])[0] == BELOW
