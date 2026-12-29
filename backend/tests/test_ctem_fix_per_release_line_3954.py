# SPDX-License-Identifier: Apache-2.0

"""#3954: a CVE fixed on several release lines keeps one fixed version per line.

Node.js fixes a CVE in 22.23.4, 24.22.1 and 26.12.1. The case collapsed the fixes to the highest
line, so an asset correctly patched on 24.22.1 counted below the fix and the case never closed.
Each running version is now compared with the fix of its own line; a version on a line no fix
names stays to validate (rule (b)), never fixed nor not affected. Cases stored with one fix per
product (a string) read as before.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any

from app.services.ctem.assets import case_versions as versions
from app.services.ctem.assets import fixed_version as fixed_versions
from app.services.ctem.assets import inventory_rows, signal_facts
from app.services.ctem.assets import version_verdict as verdicts
from app.services.ctem.cases import case_fixes
from app.services.ctem.scoping import case_fix, fix_resolution
from app.services.ctem.scoping import scope_gate as gate

NODE_FIXES = [
    {"product": "Node.js", "fixed_version": "22.23.4", "running_versions": ["22.20.0"]},
    {"product": "Node.js", "fixed_version": "24.22.1", "running_versions": ["24.22.1"]},
    {"product": "Node.js", "fixed_version": "26.12.1", "running_versions": ["26.11.0"]},
]
LINES = ["22.23.4", "24.22.1", "26.12.1"]


def _row(version: str, asset: str) -> dict[str, Any]:
    return {
        "vendor": "Node.js",
        "product": "Node.js",
        "version": version,
        "asset_ids": [asset],
        "sources": ["defender"],
    }


def test_release_lines_split_on_the_major_then_the_minor() -> None:
    assert verdicts.release_lines(LINES) == {"22.23.4": (22,), "24.22.1": (24,), "26.12.1": (26,)}
    openssl = verdicts.release_lines(["3.0.15", "3.1.7", "1.1.1w"])
    assert openssl["3.0.15"] == (3, 0) and openssl["3.1.7"] == (3, 1) and openssl["1.1.1w"] == (1,)


def test_each_version_takes_the_fix_of_its_own_line() -> None:
    assert verdicts.fix_for_line("24.22.1", LINES) == "24.22.1"
    assert verdicts.fix_for_line("22.20.0", LINES) == "22.23.4"
    assert verdicts.fix_for_line("26.13.0", LINES) == "26.12.1"
    # A line no fix names, or a version nobody can parse, has no applicable fix: to validate.
    assert verdicts.fix_for_line("20.19.0", LINES) is None
    assert verdicts.fix_for_line("unknown", LINES) is None
    # One fix applies to every version, as before.
    assert verdicts.fix_for_line("20.19.0", ["26.12.1"]) == "26.12.1"
    assert fixed_versions.fixes_of_product("24.22.1") == ["24.22.1"]
    assert fixed_versions.fixes_of_product(["22.23.4", " ", "22.23.4", "24.22.1"]) == ["22.23.4", "24.22.1"]


def test_signal_fixes_keep_one_entry_per_release_line() -> None:
    fixes = signal_facts.signal_fixes_of({"fixes": [*NODE_FIXES, {"product": "node.js", "fixed_version": "24.22.0"}]})
    assert [(f["product"], f["fixed_version"]) for f in fixes] == [
        ("Node.js", "22.23.4"),
        ("Node.js", "24.22.1"),
        ("Node.js", "26.12.1"),
    ]
    # Two products of one line each are unchanged (#2883).
    two = signal_facts.signal_fixes_of(
        {
            "fixes": [
                {"product": "Google Chrome", "fixed_version": "140.0"},
                {"product": "Microsoft Edge", "fixed_version": "140.1"},
            ]
        }
    )
    assert [(f["product"], f["fixed_version"]) for f in two] == [
        ("Google Chrome", "140.0"),
        ("Microsoft Edge", "140.1"),
    ]


def test_a_cve_case_fix_keeps_the_list_of_lines() -> None:
    fix = fix_resolution.with_product_fixes(
        case_fix.CaseFix(key="patch:vulnerability/cve-x", kind="patch", title="Patch"), {"fixes": NODE_FIXES}
    )
    assert fix.fixed_versions == {"Node.js": LINES}
    assert fix.fixed_version is None
    one = fix_resolution.with_product_fixes(
        case_fix.CaseFix(key="k", kind="patch", title="t"),
        {"fixes": [{"product": "Node.js", "fixed_version": "24.22.1"}]},
    )
    assert one.fixed_versions == {"Node.js": "24.22.1"} and one.fixed_version == "24.22.1"


def test_a_stored_collapsed_fix_takes_the_lines_a_joining_signal_names() -> None:
    merged = case_fixes.merged_product_fixes({"Node.js": "26.12.1"}, {"Node.js": LINES})
    assert merged == {"Node.js": LINES}
    assert case_fixes.merged_product_fixes({"Node.js": "26.12.1"}, {"Node.js": "26.12.2"}) == {"Node.js": "26.12.2"}


def test_running_versions_compare_each_version_with_its_own_line() -> None:
    rows = [_row("24.22.1", "a"), _row("22.20.0", "b"), _row("26.12.1", "c"), _row("20.19.0", "d")]
    answer = versions.running_versions(
        rows, product_label="Node.js", fixed_version=None, fixed_lines=LINES, platform_neutral=True
    )
    assert answer is not None
    status = {r["version"]: (r["status"], r.get("status_reason"), r.get("fixed_version")) for r in answer["versions"]}
    assert status["24.22.1"] == ("fixed", None, "24.22.1")
    assert status["22.20.0"] == ("below_fixed", None, "22.23.4")
    assert status["26.12.1"] == ("fixed", None, "26.12.1")
    assert status["20.19.0"] == ("not_comparable", inventory_rows.FIX_NOT_KNOWN_FOR_LINE, None)
    assert (answer["assets_on_fixed"], answer["assets_below_fixed"], answer["assets_not_comparable"]) == (2, 1, 1)
    assert answer["assets_fix_not_known_for_line"] == 1
    assert answer["fixed_lines"] == LINES
    assert not versions.all_on_fixed(answer)


def test_every_asset_on_its_line_fix_closes_the_case() -> None:
    rows = [_row("24.22.1", "a"), _row("22.23.4", "b"), _row("26.13.0", "c")]
    answer = versions.running_versions(
        rows, product_label="Node.js", fixed_version=None, fixed_lines=LINES, platform_neutral=True
    )
    assert answer is not None and versions.all_on_fixed(answer)


def test_patch_products_and_merge_serve_the_lines() -> None:
    case = SimpleNamespace(
        id=uuid.uuid4(),
        organization_id=uuid.uuid4(),
        remediation_kind="patch",
        product_label="Node.js",
        fixed_version=None,
        fixed_versions={"Node.js": LINES},
    )
    assert versions.patch_products(case) == [("Node.js", LINES)]
    rows = [_row("24.22.1", "a")]
    one = versions.running_versions(
        rows, product_label="Node.js", fixed_version=None, fixed_lines=LINES, platform_neutral=True, with_devices=True
    )
    merged = versions.merge_product_answers([("Node.js", LINES, one)], with_devices=True)
    assert merged is not None
    assert merged["fix_per"] == "release_line"
    assert merged["fixed_lines"] == {"Node.js": LINES}
    assert merged["fixed_versions"] == {"Node.js": "22.23.4, 24.22.1, 26.12.1"}
    assert merged["versions"][0]["fixed_version"] == "24.22.1"
    assert (merged["assets_on_fixed"], merged["assets_below_fixed"]) == (1, 0)
    assert versions.all_on_fixed(merged)


def test_a_case_stored_with_one_fix_per_product_reads_as_before() -> None:
    case = SimpleNamespace(
        remediation_kind="patch", product_label="Node.js", fixed_version=None, fixed_versions={"Node.js": "26.12.1"}
    )
    assert versions.patch_products(case) == [("Node.js", "26.12.1")]
    rows = [_row("24.22.1", "a")]
    answer = versions.running_versions(rows, product_label="Node.js", fixed_version="26.12.1", platform_neutral=True)
    assert answer is not None and answer["assets_below_fixed"] == 1 and "fixed_lines" not in answer


def test_patch_product_states_read_each_asset_against_its_line() -> None:
    found = [
        {
            "name": "web-1",
            "asset_id": "a",
            "vendor": "Node.js",
            "product": "Node.js",
            "version": "24.22.1",
            "sources": ["defender"],
        },
        {
            "name": "web-2",
            "asset_id": "b",
            "vendor": "Node.js",
            "product": "Node.js",
            "version": "22.1.0",
            "sources": ["defender"],
        },
    ]
    states = inventory_rows.patch_product_states("Node.js", LINES, found)
    assert states["web-1"]["seen"]["status"] == "fixed"
    assert states["web-2"]["seen"]["status"] == "below_fixed"


def test_the_scope_gate_reads_every_line_fix() -> None:
    evidence = {"case_fix": {"fixed_versions": {"Node.js": LINES}}}
    assert gate.evidence_branch_fixes(evidence) == LINES
