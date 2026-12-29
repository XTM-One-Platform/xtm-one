# SPDX-License-Identifier: Apache-2.0

"""A patch case of macOS compares each device with the fix of its own release line, whatever name macOS has (#6694)."""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest

from app.services.ctem.assets import case_products, inventory_rows, product_fixes, product_keys
from app.services.ctem.assets import case_versions as versions
from app.services.ctem.assets import version_verdict as verdicts
from app.services.ctem.assets.source_issue import SourceIssue
from app.services.ctem.cases import case_asset_table as table
from app.services.ctem.cases import case_fixes, cve_mappings, mapped_cves
from app.services.ctem.cases import cases as rules
from app.services.inventory import systems

NOW = datetime(2026, 12, 20, 12, 0, tzinfo=UTC)
EARLY = (NOW - timedelta(days=3)).isoformat()
LATE = (NOW - timedelta(days=1)).isoformat()
TWO_LINES = ["26.7.3", "27.2.1"]
MACOS_LABELS = ("macOS", "apple_macos", "mac_os", "apple mac_os", "mac os", "Apple Mac Os")
#: The four versions of the issue, and what each is against the fix of its own line.
OWN_LINE = [
    ("26.5.2", "below_fixed", "26.7.3"),
    ("26.7.3", "fixed", "26.7.3"),
    ("27.1", "below_fixed", "27.2.1"),
    ("27.2.1", "fixed", "27.2.1"),
]


def _case(fixes: Any, label: str = "macOS", fixed_version: str | None = None) -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid.uuid4(),
        remediation_kind="patch",
        product_label=label,
        fixed_versions=fixes,
        fixed_version=fixed_version,
    )


def _finding(version: str, **over: Any) -> dict[str, Any]:
    return {
        "id": str(uuid.uuid4()),
        "source_provider": "defender",
        "asset_id": str(uuid.uuid5(uuid.NAMESPACE_DNS, "mac-1")),
        "asset_name": "mac-1",
        "state": "open",
        "software": "Apple Mac Os",
        "software_vendor": "apple",
        "software_product": "mac_os",
        "installed_version": version,
        "first_seen_at": EARLY,
        "last_seen_at": EARLY,
        **over,
    }


def _retest(version: str, product: str = "macOS", at: str = LATE) -> dict[str, Any]:
    return {
        "conclusive": True,
        "evidence_type": "remediation",
        "provider": "openaev",
        "ref": "r-1",
        "at": at,
        "running_versions": [{"asset": "mac-1", "product": product, "version": version}],
    }


def _fold(case: Any, *, findings: Any = (), validations: Any = (), **asset: Any) -> tuple[dict[str, Any], Any]:
    member = {
        "name": "mac-1",
        "asset_id": str(uuid.uuid5(uuid.NAMESPACE_DNS, "mac-1")),
        "in_inventory": True,
        **asset,
    }
    out = table.fold(
        affected={"assets": [member]},
        findings=list(findings),
        products=case_products.case_products(case),
        case_fixed_version=case.fixed_version,
        validations=list(validations),
        remediation_kind="patch",
        now=NOW,
    )
    [row] = out["rows"]
    return row, out


@pytest.mark.parametrize(("version", "status", "fix"), OWN_LINE)
def test_a_retest_is_compared_with_the_fix_of_its_own_line(version: str, status: str, fix: str) -> None:
    row, out = _fold(_case({"macOS": TWO_LINES}), validations=[_retest(version)])
    assert row["state"] == ("exposed" if status == "below_fixed" else "fixed")
    assert row["fixed_version"] == fix
    assert out["closing"]["text"].startswith("Every device is fixed") is (status == "fixed")


@pytest.mark.parametrize(("version", "status", "fix"), OWN_LINE)
def test_a_finding_version_is_compared_with_the_fix_of_its_own_line(version: str, status: str, fix: str) -> None:
    row, _out = _fold(_case({"macOS": TWO_LINES}), findings=[_finding(version)])
    assert (row["version_status"], row["fixed_version"]) == (status, fix)
    said = verdicts.case_verdict(version, TWO_LINES, own_os=True)
    assert (said.status, said.fix) == (verdicts.FIXED if status == "fixed" else verdicts.BELOW, fix)
    assert "_readings" not in row


def test_one_known_fix_says_nothing_of_another_line() -> None:
    case = _case({"macOS": "26.7.3"}, fixed_version="26.7.3")
    row, out = _fold(case, validations=[_retest("27.1")])
    assert row["state"] == "fix_unknown" and row["fixed_version"] is None
    assert inventory_rows.FIX_NOT_KNOWN_FOR_LINE in row["state_reason"]
    assert out["closing"]["closable"] is False
    row, _out = _fold(case, findings=[_finding("27.1")])
    assert row["version_status"] == "not_comparable" and row["state"] == "exposed"


def test_an_incomplete_version_is_compared_as_its_source_gave_it() -> None:
    row, _out = _fold(_case({"macOS": TWO_LINES}), findings=[_finding("Tahoe 26.7")])
    assert row["version_status"] == "not_comparable"
    row, _out = _fold(_case({"macOS": TWO_LINES}), findings=[_finding("Tahoe 26.5")])
    assert row["version_status"] == "below_fixed" and row["fixed_version"] == "26.7.3"
    row, _out = _fold(_case({"macOS": TWO_LINES}), validations=[_retest("Tahoe 26.7")])
    assert row["state"] == "fix_unknown"


def test_a_newer_retest_on_a_line_without_a_fix_overrules_an_older_fixed() -> None:
    case = _case({"macOS": "26.7.3"}, fixed_version="26.7.3")
    held = {"versions": ["macOS 26.7.3"], "status": "fixed", "version_reading": {"synced_at": EARLY}}
    row, _out = _fold(case, validations=[_retest("27.1")], **held)
    assert row["state"] == "fix_unknown"
    # An older retest, or a version that is only incomplete, says nothing against it.
    held["version_reading"] = {"synced_at": LATE}
    row, _out = _fold(case, validations=[_retest("27.1", at=EARLY)], **held)
    assert row["state"] == "fixed"
    held["version_reading"] = {"synced_at": EARLY}
    row, _out = _fold(case, validations=[_retest("Tahoe 26.7")], **held)
    assert row["state"] == "fixed"


@pytest.mark.parametrize("label", MACOS_LABELS)
def test_every_name_of_macos_is_one_product(label: str) -> None:
    assert product_keys.os_family_of(label) == "macOS"
    for vendor, product in (("apple", "mac_os"), ("Apple", "macOS"), (None, "Mac OS X"), ("apple", "macos")):
        assert inventory_rows.matches_case(label, vendor, product)
        _keys, index = versions._row_index([(vendor, product, "26.5.2", [])])
        assert versions._label_candidates(index, product_keys.folded_key(label)) == [0]
        assert list(versions.matching_product_keys([product.lower(), "chrome", "macos server"], [label])) == [
            product.lower()
        ]
    row, _out = _fold(_case({label: TWO_LINES}, label=label), findings=[_finding("26.5.2")])
    assert row["other_products"] == [] and row["running_versions"] == ["Apple Mac Os 26.5.2"]
    assert row["version_status"] == "below_fixed"


@pytest.mark.parametrize(("vendor", "product"), [("apple", "macOS Server"), ("apple", "Safari for macOS")])
def test_a_product_that_only_mentions_macos_stays_another_one(vendor: str, product: str) -> None:
    assert product_keys.os_family_of(product) is None
    assert systems.bare(product) is None
    assert not inventory_rows.matches_case(product, "apple", "mac_os")
    assert table.fix_of_reading(f"{product} 5.1", table.product_fix_keys([("macOS", "26.7.3")])) is None


def test_the_family_of_a_windows_server_label_is_unchanged() -> None:
    for label in ("Windows Server 2025 (Server Core installation)", "Windows Server 2022", "windows_11"):
        assert product_keys.os_family_of(label) == "Windows"


def test_a_label_naming_a_line_never_takes_another_one() -> None:
    assert not inventory_rows.matches_case("macOS 26", "apple", "mac_os")
    for label in ("macOS 26", "macOS 26.5", "Apple macOS 26"):
        assert product_keys.os_family_of(label) == "macOS"
        assert case_products.is_case_product(_finding("26.5.2"), [label])
        assert not case_products.is_case_product(_finding("27.1"), [label])
        assets = [
            {"asset_id": "a", "name": "a", "os_version": "26.5.2"},
            {"asset_id": "b", "name": "b", "os_version": "27.1"},
        ]
        assert [r["asset_id"] for r in versions.os_rows(assets, product_label=label)] == ["a"]
    assert len(versions.os_rows(assets, product_label="macOS")) == 2


def test_a_stored_map_with_two_names_reads_as_one_product() -> None:
    case = _case({"mac_os": "26.7.3", "macOS": "27.2.1"}, label="mac_os, macOS")
    assert case_products.case_products(case) == [("mac_os", ("26.7.3", "27.2.1"))]
    assert versions.patch_products(case) == [("mac_os", TWO_LINES)]
    row, _out = _fold(case, findings=[_finding("27.1")])
    assert (row["version_status"], row["fixed_version"]) == ("below_fixed", "27.2.1")
    assert case_fixes.merged_product_fixes({"mac_os": "26.7.3"}, {"macOS": "27.2.1"}) == {"mac_os": TWO_LINES}
    assert product_fixes.product_fixes(case.fixed_versions) == {"mac_os": TWO_LINES}
    assert product_fixes.product_fixes({"Windows 11": "10.0.1", "": "1"}) == {"Windows 11": ["10.0.1"]}
    # The higher fix of a line wins, a recorded fix is never lowered.
    assert case_fixes.merged_product_fixes({"macOS": ["26.7.3", "27.2.1"]}, {"mac_os": "26.7.1"}) == {
        "macOS": TWO_LINES
    }


def test_macos_beside_another_product_keeps_its_lines_apart() -> None:
    case = _case({"macOS": TWO_LINES, "Google Chrome": "150.0.1"}, label="macOS, Google Chrome")
    row, _out = _fold(case, validations=[_retest("27.1", product="Apple Mac Os")], findings=[_finding("27.1")])
    assert (row["state"], row["version_status"], row["fixed_version"]) == ("exposed", "below_fixed", "27.2.1")
    chrome = _finding("150.0.1", software="Google Chrome", software_vendor="google", software_product="chrome")
    row, _out = _fold(case, findings=[chrome])
    assert (row["version_status"], row["fixed_version"]) == ("fixed", "150.0.1")


def test_lines_of_another_product_are_compared_apart_too() -> None:
    case = _case({"Node.js": ["24.22.1", "26.12.1"]}, label="Node.js")
    node = {"software": "Node.js", "software_vendor": "", "software_product": "node.js"}
    for version, status in (("24.22.1", "fixed"), ("26.1.0", "below_fixed"), ("25.0.0", "not_comparable")):
        row, _out = _fold(case, findings=[_finding(version, **node)])
        assert row["version_status"] in ({status, "not_read"} if status == "not_comparable" else {status})


def _mapping(cve: str, fix: str, product: str = "macOS") -> dict[str, str]:
    return {"cve": cve, "basis": "vendor advisory", "product": product, "fixed_version": fix}


@pytest.mark.parametrize("cves", [("CVE-2026-0001", "CVE-2026-0001"), ("CVE-2026-0001", "CVE-2026-0002")])
def test_every_fix_given_in_one_call_is_stored(cves: tuple[str, str]) -> None:
    case = _case({}, fixed_version=None)
    db = MagicMock()
    added: list[Any] = []
    db.add.side_effect = added.append
    mappings = cve_mappings.cve_mappings([_mapping(cves[0], "26.7.1"), _mapping(cves[1], "27.2", "mac_os")])
    assert mapped_cves.record_mapped_fixes(db, case, mappings, actor="agent-1", now=NOW) is True
    assert case.fixed_versions == {"macOS": ["26.7.1", "27.2"]} and case.fixed_version is None
    assert mapped_cves.record_mapped_fixes(db, case, mappings, actor="agent-1", now=NOW) is False
    added.clear()
    written = mapped_cves.record_mapped_cves(db, case, mappings, actor="agent-1", history=[], now=NOW)
    assert written == list(dict.fromkeys(cves))
    [event] = added
    assert mapped_cves.mapped_cves(event.evidence) == written
    if cves[0] == cves[1]:
        [entry] = json.loads(event.evidence)["mapped"]
        assert [f["fixed_version"] for f in entry["fixes"]] == ["26.7.1", "27.2"]


def test_the_fix_a_case_keeps_beside_its_label_stays_with_a_new_line() -> None:
    case = _case({}, fixed_version="26.7.3")
    db = MagicMock()
    assert mapped_cves.record_mapped_fixes(
        db, case, cve_mappings.cve_mappings([_mapping("CVE-2026-0001", "27.2.1")]), actor="agent-1", now=NOW
    )
    assert case.fixed_versions == {"macOS": TWO_LINES} and case.fixed_version is None
    # The one fix of another product is not a line of macOS: it is never replaced.
    other = _case({}, label="Google Chrome", fixed_version="150.0.1")
    mapped_cves.record_mapped_fixes(
        db, other, cve_mappings.cve_mappings([_mapping("CVE-2026-0001", "27.2.1")]), actor="agent-1", now=NOW
    )
    assert other.fixed_versions == {"macOS": "27.2.1"} and other.fixed_version == "150.0.1"


@pytest.mark.parametrize(
    ("running", "expected"),
    [(["26.7.3"], True), (["27.1"], False), (["26.7.3", "27.1"], False), (["Tahoe 26.7"], False), (["26.5.2"], False)],
)
def test_no_issue_settles_on_the_fix_of_another_line(running: list[str], expected: bool) -> None:
    issue = SourceIssue(
        source="opencti",
        external_id="1",
        name="CVE-2026-0001",
        cve="CVE-2026-0001",
        product="macOS",
        fixed_version="26.7.3",
    )
    assert rules.fixed_below_running(issue, running) is expected
