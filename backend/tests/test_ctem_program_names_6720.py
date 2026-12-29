# SPDX-License-Identifier: Apache-2.0

"""#6720: one program spelled two ways is one product, a package never is, and an older copy is never hidden."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from app.services.ctem.assets import case_flaw, case_products, inventory_rows, member_states, product_keys
from app.services.ctem.assets import case_versions as versions
from app.services.ctem.cases import case_asset_table as table
from app.services.ctem.core.program_names import program_key

NOW = datetime(2026, 12, 20, 12, 0, tzinfo=UTC)
EARLY = (NOW - timedelta(days=3)).isoformat()
LATE = (NOW - timedelta(days=1)).isoformat()
FIX = "24.22.1"


@pytest.mark.parametrize(
    ("label", "vendor", "product"),
    [
        ("Node.js", "nodejs", "nodejs"),
        ("Node.js", "OpenJS Foundation", "node.js"),
        ("Visual Studio Code", "microsoft", "visual_studio_code"),
        ("Microsoft Visual Studio Code", "microsoft", "visual_studio_code"),
        ("7-Zip", "7-zip", "7zip"),
        ("Notepad++", "notepad++", "notepad++"),
        (".NET Runtime", "microsoft", ".net_runtime"),
        ("Python 3.12", "python", "python_3.12"),
    ],
)
def test_one_program_spelled_two_ways_is_one_product(label: str, vendor: str, product: str) -> None:
    assert inventory_rows.matches_case(label, vendor, product)
    assert case_products.is_case_product({"software_vendor": vendor, "software_product": product}, [label])
    assert product in inventory_rows.covered_keys((product, "firefox"), product_keys.product_keys(label))
    assert product in versions.matching_product_keys((product, "firefox"), [label])


@pytest.mark.parametrize(
    ("label", "vendor", "product"),
    [
        ("Node.js", "", "js"),
        ("Node.js", "", "node-fetch"),
        ("Python 3.12", "python", "python_312"),
        (".NET", "", "net"),
        ("Google Chrome", "google", "chrome_remote_desktop"),
        ("Visual Studio", "microsoft", "visual_studio_code"),
        ("Notepad", "", "notepad++"),
    ],
)
def test_another_program_is_never_the_product(label: str, vendor: str, product: str) -> None:
    assert not inventory_rows.matches_case(label, vendor, product)


@pytest.mark.parametrize(
    ("label", "product"),
    [("cross-env", "crossenv"), ("lodash.merge", "lodash-merge"), ("node-fetch", "nodefetch")],
)
def test_two_packages_apart_by_a_separator_stay_two(label: str, product: str) -> None:
    assert not inventory_rows.matches_case(label, "", product, package=True)
    assert inventory_rows.matches_case(label, "", label, package=True)
    assert not inventory_rows.row_matches(label, {"product": product, "package": True})
    for marker in ({"software_purl": f"pkg:npm/{product}@1.0.0"}, {"software_ecosystem": "npm"}):
        assert not case_products.is_case_product({"software_product": product, **marker}, [label])
    assert not case_products.is_case_product({"software_product": product}, [label], package=True)
    # The version answers of a dependency CVE, and a row that carries a purl, read the name as written.
    groups = [("", product, "1.0.0", [uuid.uuid4()], True, True)]
    assert versions.inventory_version_answers(groups, {}, [label]) == ({}, {})


def test_a_word_of_the_label_is_tested_on_the_label_as_written() -> None:
    assert case_products.is_case_product({"software_product": "chrome"}, ["Google Chrome"])
    for product, label in (("node", "node-fetch"), ("react", "react-dom"), ("lodash", "lodash.merge")):
        assert not case_products.is_case_product({"software_product": product}, [label]), label
    # The words a label is cut at are its own: no bare "js" or "fetch".
    assert product_keys.product_keys("Node.js") == ("node.js",)
    assert product_keys.product_keys("node-fetch") == ("node-fetch",)


def test_the_key_keeps_what_a_separator_says() -> None:
    assert program_key("Node.js") == program_key("nodejs") == program_key("NODE_JS")
    assert program_key("Windows 1.1") != program_key("Windows 11")
    assert program_key("Python 3 12") != program_key("Python 312")
    assert program_key(".NET") != program_key("net")
    assert program_key("C#") != program_key("C")
    assert program_key("") == ""


def _row(name: str, version: str, product: str = "nodejs", **over: Any) -> dict[str, Any]:
    return {
        "name": name,
        "asset_id": str(uuid.uuid5(uuid.NAMESPACE_DNS, name)),
        "vendor": "nodejs",
        "product": product,
        "version": version,
        "sources": ["defender"],
        **over,
    }


#: The affected range a source states for the flaw: it says 24.23.0 is past it (#6750).
STATED = case_flaw.CaseFlaw((("Node.js 24.0.0", f"<{FIX}"),))


def _on(
    rows: list[dict[str, Any]],
    *,
    fixed: str | None = FIX,
    lines: tuple[str, ...] = (),
    flaw: case_flaw.CaseFlaw = case_flaw.NO_FLAW,
) -> dict[str, Any]:
    return inventory_rows.versions_on_assets(
        rows, product_label="Node.js", fixed_version=fixed, platform_neutral=True, fixed_lines=lines, flaw=flaw
    )["lapt-1"]


def test_an_older_copy_decides_and_is_named_with_its_place() -> None:
    seen = _on(
        [
            _row("lapt-1", "24.22.1", product="node.js", vendor="OpenJS"),
            _row("lapt-1", "18.15.0", bundled_in="Visual Studio Build Tools"),
        ]
    )
    assert seen["status"] == "below_fixed"
    assert seen["second_copy"] == {"version": "18.15.0", "where": "Visual Studio Build Tools", "fixed": ["24.22.1"]}
    # One copy, or every copy on the fix, names none.
    assert "second_copy" not in _on([_row("lapt-1", "18.15.0")])
    both = [_row("lapt-1", "24.22.1"), _row("lapt-1", "24.23.0", product="node.js")]
    assert "second_copy" not in _on(both, flaw=STATED)


def test_a_version_on_its_own_line_is_compared_with_the_fix_of_that_line() -> None:
    assert _on([_row("lapt-1", "24.23.0")], flaw=STATED)["status"] == "fixed"
    # #6750: with one fix and no stated range, nothing says whether 24.23 is on the line of 24.22.1.
    assert _on([_row("lapt-1", "24.23.0")])["status"] == "not_comparable"
    assert _on([_row("lapt-1", "20.1.0")])["status"] == "below_fixed"
    lines = ("24.22.1", "26.0.5")
    assert _on([_row("lapt-1", "26.1.0")], fixed=None, lines=lines)["status"] == "fixed"
    seen = _on([_row("lapt-1", "25.1.0")], fixed=None, lines=lines)
    assert (seen["status"], seen["status_reason"]) == ("not_comparable", inventory_rows.FIX_NOT_KNOWN_FOR_LINE)


def _fold(asset: dict[str, Any], findings: list[dict[str, Any]] | None = None, **over: Any) -> dict[str, Any]:
    name = "lapt-1"
    given = {"name": name, "asset_id": str(uuid.uuid5(uuid.NAMESPACE_DNS, name)), "in_inventory": True, **asset}
    out: dict[str, Any] = table.fold(
        affected={"assets": [given]},
        findings=findings or [],
        products=[("Node.js", FIX)],
        case_fixed_version=FIX,
        now=NOW,
        **over,
    )
    [row] = out["rows"]
    return {**row, "closable": out["closing"]["closable"]}


def _copy(version: str, status: str, where: str | None = "Visual Studio Build Tools") -> dict[str, Any]:
    return {
        "versions": [f"Node.js {version}", "Node.js 24.22.1"],
        "status": status,
        "second_copy": {"version": version, "where": where, "fixed": ["24.22.1"], "product": "Node.js"},
        "version_reading": {"synced_at": EARLY},
    }


def test_a_device_with_an_older_copy_below_the_fix_is_exposed_and_names_it() -> None:
    row = _fold(_copy("18.15.0", "below_fixed"))
    assert row["state"] == "exposed" and row["affected"]
    assert row["state_reason"] == "also has Node.js 18.15.0 in Visual Studio Build Tools, below the fix"
    assert row["second_copy"] == {"name": "Node.js 18.15.0", "where": "Visual Studio Build Tools"}
    assert "_second_copy" not in row
    bare = _fold(_copy("18.15.0", "below_fixed", where=None))
    assert bare["state_reason"] == "also has Node.js 18.15.0, below the fix"


def test_an_older_copy_with_no_known_fix_is_fix_unknown_and_keeps_the_case_open() -> None:
    row = _fold(_copy("26.1.0", "not_comparable"))
    assert row["state"] == "fix_unknown" and not row["closable"]
    assert row["second_copy"] == {"name": "Node.js 26.1.0", "where": "Visual Studio Build Tools"}
    # A retest that read the copy on the fix says nothing of the other one.
    retest = {
        "conclusive": True,
        "evidence_type": "remediation",
        "provider": "openaev",
        "ref": "r-1",
        "at": NOW.isoformat(),
        "running_versions": [{"asset": "lapt-1", "product": "nodejs", "version": "24.22.1"}],
    }
    assert _fold({"versions": ["Node.js 24.22.1"]}, validations=[retest])["state"] == "fixed"
    assert _fold(_copy("26.1.0", "not_comparable"), validations=[retest])["state"] == "fix_unknown"
    # #6749: an undated reading that agrees on that copy leaves nothing to settle: the older copy decides, by name.
    for version, status, state in (("18.15.0", "below_fixed", "exposed"), ("26.1.0", "not_comparable", "fix_unknown")):
        undated = _fold({**_copy(version, status), "version_reading": None}, validations=[retest])
        assert (undated["state"], undated["validated"].get("unsettled_by")) == (state, None)
        assert undated["second_copy"] == {"name": f"Node.js {version}", "where": "Visual Studio Build Tools"}


def _finding(version: str, state: str, **over: Any) -> dict[str, Any]:
    return {
        "id": str(uuid.uuid4()),
        "source_provider": "defender",
        "asset_id": str(uuid.uuid5(uuid.NAMESPACE_DNS, "lapt-1")),
        "asset_name": "lapt-1",
        "state": state,
        "first_seen_at": EARLY,
        "last_seen_at": LATE,
        "software_vendor": "nodejs",
        "software_product": "nodejs",
        "software": "nodejs",
        "installed_version": version,
        **over,
    }


def test_the_finding_of_the_other_spelling_is_the_case_product_never_another_product() -> None:
    row = _fold({"versions": ["Node.js 24.12.0.0"], "status": "below_fixed"}, [_finding("24.12.0.0", "open")])
    assert row["state"] == "exposed" and row["other_products"] == []
    assert [s["provider"] for s in row["sources"]] == ["defender"]
    # The same version under the other spelling is not listed twice.
    assert row["running_versions"] == ["Node.js 24.12.0.0"]
    # A device the inventory does not read: the source's version is compared with the case product's fix.
    unread = table.fold(
        affected={"assets": []},
        findings=[_finding("24.12.0.0", "open")],
        products=[("Node.js", FIX), ("Google Chrome", "150.0")],
        now=NOW,
    )["rows"][0]
    assert (unread["fixed_version"], unread["version_status"]) == (FIX, "below_fixed")


def test_the_gate_reads_the_other_spelling_and_the_close_pass_keeps_the_member_open() -> None:
    states = member_states.member_states("Node.js", FIX, [_row("lapt-1", "24.12.0.0")])
    assert states["lapt-1"]["seen"]["status"] == "below_fixed"
    package = _row("lapt-1", "6.0.0", product="crossenv", package=True)
    assert member_states.member_states("cross-env", "7.0.0", [package]) == {}
