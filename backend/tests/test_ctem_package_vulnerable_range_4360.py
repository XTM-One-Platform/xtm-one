# SPDX-License-Identifier: Apache-2.0

"""#4360: a repository package upgrade case reads the Dependabot vulnerable range of each alert.

A monorepo runs a package at 3.1.5, 5.1.9, 10.2.6, 11.0.8 and 11.0.10 across its lockfiles; the
alerts say ``>= 10.0.0, < 10.2.7`` (fixed in 10.2.7) and ``>= 11.0.0, < 11.0.10`` (fixed in
11.0.10). Only 10.2.6 and 11.0.8 are below the fix; 3.1.5 and 5.1.9 are outside every range, not
affected; 11.0.10 is on its line's fix. A case whose signals carry no range reads as before.
"""

from __future__ import annotations

from typing import Any

from app.services.ctem.assets import case_versions as versions
from app.services.ctem.assets import fixed_version as fixed_versions
from app.services.ctem.assets import inventory_rows
from app.services.ctem.assets import version_match as match

EVIDENCES: list[dict[str, Any]] = [
    {
        "affected_package": "next",
        "vulnerable_range": ">= 10.0.0, < 10.2.7",
        "fixed_version": "10.2.7",
        "manifest_path": "apps/web/yarn.lock",
        "scope": "runtime",
    },
    {
        "affected_package": "next",
        "vulnerable_range": ">= 11.0.0, < 11.0.10",
        "fixed_version": "11.0.10",
        "manifest_path": "apps/docs/package-lock.json",
        "scope": "development",
    },
]


def _rows(*versions_seen: str) -> list[dict[str, Any]]:
    return [
        {"vendor": "", "product": "next", "version": v, "asset_ids": ["repo-1"], "sources": ["github"]}
        for v in versions_seen
    ]


def _by_version(answer: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {row["version"]: row for row in answer["versions"]}


def test_ranges_read_the_dependabot_forms() -> None:
    assert fixed_versions.in_range("10.2.6", ">= 10.0.0, < 10.2.7") is True
    assert fixed_versions.in_range("10.2.7", ">= 10.0.0, < 10.2.7") is False
    assert fixed_versions.in_range("3.1.5", ">= 10.0.0, < 10.2.7") is False
    assert fixed_versions.in_range("1.1", ">=1.0 <1.2") is True
    assert fixed_versions.in_range("2.0.0", "< 1.0 || >= 2.0.0, < 2.1.0") is True
    assert fixed_versions.in_range("4.17.20", "= 4.17.20") is True
    # A form no parser reads is no range: the caller keeps its fixed-version comparison.
    assert fixed_versions.parse_range("[1.0,1.2)") is None
    assert fixed_versions.in_range("unknown", "< 1.0") is None


def test_signal_fix_ranges_keep_one_row_per_alert_with_manifest_and_scope() -> None:
    ranges = versions.signal_fix_ranges([*EVIDENCES, EVIDENCES[0], {"affected_package": "next"}])
    assert ranges == [
        {
            "range": ">= 10.0.0, < 10.2.7",
            "fixed_version": "10.2.7",
            "manifest_path": "apps/web/yarn.lock",
            "scope": "runtime",
        },
        {
            "range": ">= 11.0.0, < 11.0.10",
            "fixed_version": "11.0.10",
            "manifest_path": "apps/docs/package-lock.json",
            "scope": "development",
        },
    ]


def test_only_versions_inside_a_range_are_below_the_fix() -> None:
    answer = versions.running_versions(
        _rows("3.1.5", "5.1.9", "10.2.6", "11.0.8", "11.0.10"),
        product_label="next",
        fixed_version="11.0.10",
        fixed_ranges=versions.signal_fix_ranges(EVIDENCES),
    )
    assert answer is not None
    rows = _by_version(answer)
    assert rows["10.2.6"]["status"] == "below_fixed" and rows["10.2.6"]["fixed_version"] == "10.2.7"
    assert rows["11.0.8"]["status"] == "below_fixed" and rows["11.0.8"]["fixed_version"] == "11.0.10"
    assert rows["3.1.5"]["status"] == inventory_rows.NOT_AFFECTED
    assert rows["5.1.9"]["status"] == inventory_rows.NOT_AFFECTED
    assert rows["11.0.10"]["status"] == "fixed"
    assert rows["10.2.6"]["manifests"] == [{"manifest_path": "apps/web/yarn.lock", "scope": "runtime"}]
    assert rows["11.0.8"]["manifests"] == [{"manifest_path": "apps/docs/package-lock.json", "scope": "development"}]
    # #4441: a row outside every range still names where the dependency is declared.
    assert rows["3.1.5"]["manifests"] == [
        {"manifest_path": "apps/web/yarn.lock", "scope": "runtime"},
        {"manifest_path": "apps/docs/package-lock.json", "scope": "development"},
    ]
    assert rows["11.0.10"]["manifests"] == rows["3.1.5"]["manifests"]
    assert len(answer["fixed_ranges"]) == 2


def test_a_version_past_a_range_below_the_target_is_not_affected() -> None:
    """#4441 (was UX r1 B1 on #4372): 10.2.8 is past the 10.x range but below the target 11.0.10.

    It is outside every range, so not affected, and names no fix of its own: a per-row 10.2.7 beside
    "Fixed or later" contradicted the case's target. 11.0.10, on the target, is fixed.
    """
    answer = versions.running_versions(
        _rows("3.1.5", "10.2.8", "11.0.10"),
        product_label="next",
        fixed_version="11.0.10",
        fixed_ranges=versions.signal_fix_ranges(EVIDENCES),
    )
    assert answer is not None
    rows = _by_version(answer)
    assert rows["10.2.8"]["status"] == inventory_rows.NOT_AFFECTED and "fixed_version" not in rows["10.2.8"]
    assert rows["11.0.10"]["status"] == "fixed" and "fixed_version" not in rows["11.0.10"]
    assert answer["upgrade_target"] == "11.0.10"
    assert rows["3.1.5"]["status"] == inventory_rows.NOT_AFFECTED and "fixed_version" not in rows["3.1.5"]


def test_assets_outside_every_range_count_as_not_exposed() -> None:
    rows = [
        {"vendor": "", "product": "next", "version": "3.1.5", "asset_ids": ["repo-a"], "sources": ["github"]},
        {"vendor": "", "product": "next", "version": "11.0.10", "asset_ids": ["repo-b"], "sources": ["github"]},
    ]
    answer = versions.running_versions(
        rows, product_label="next", fixed_version="11.0.10", fixed_ranges=versions.signal_fix_ranges(EVIDENCES)
    )
    assert answer is not None
    assert answer["assets_below_fixed"] == 0
    assert answer["assets_not_affected"] == 1 and answer["assets_on_fixed"] == 1
    assert versions.all_on_fixed(answer) is True
    result = match.version_match(answer, product_label="next", fixed_version="11.0.10", affected=None)
    assert result["fixed_comparison"] == "none_below"


def test_the_match_states_the_ranges_instead_of_no_affected() -> None:
    answer = versions.running_versions(
        _rows("3.1.5", "10.2.6"),
        product_label="next",
        fixed_version="11.0.10",
        fixed_ranges=versions.signal_fix_ranges(EVIDENCES),
    )
    affected = versions.affected_text(answer["fixed_ranges"])
    assert affected == ">= 10.0.0, < 10.2.7 (fixed in 10.2.7); >= 11.0.0, < 11.0.10 (fixed in 11.0.10)"
    result = match.version_match(answer, product_label="next", fixed_version="11.0.10", affected=affected)
    assert result["affected"] == affected and result["affected"] != match.NO_AFFECTED
    assert result["assets_below_fixed"] == 1 and result["fixed_comparison"] == "below"
    assert result["blind"] is False


def test_no_range_keeps_the_single_fix_comparison() -> None:
    plain = [{k: v for k, v in e.items() if k != "vulnerable_range"} for e in EVIDENCES]
    assert versions.signal_fix_ranges(plain) == []
    assert versions.affected_text([]) is None
    answer = versions.running_versions(
        _rows("3.1.5", "11.0.10"),
        product_label="next",
        fixed_version="11.0.10",
        fixed_ranges=versions.signal_fix_ranges(plain),
    )
    assert answer is not None
    rows = _by_version(answer)
    assert rows["3.1.5"]["status"] == "below_fixed" and rows["11.0.10"]["status"] == "fixed"
    assert "fixed_ranges" not in answer and "assets_not_affected" not in answer


def test_one_advisory_without_a_readable_range_keeps_the_single_fix_comparison() -> None:
    """Review on #4372: a dropped range never turns the versions only it covers into not affected."""
    no_range = {"affected_package": "next", "fixed_version": "5.2.0", "manifest_path": "apps/legacy/yarn.lock"}
    maven = {**no_range, "vulnerable_range": "[5.0,5.2)"}
    for extra in (no_range, maven):
        assert versions.signal_fix_ranges([*EVIDENCES, extra]) == []
        answer = versions.running_versions(
            _rows("5.1.9", "11.0.10"),
            product_label="next",
            fixed_version="11.0.10",
            fixed_ranges=versions.signal_fix_ranges([*EVIDENCES, extra]),
        )
        assert answer is not None
        assert _by_version(answer)["5.1.9"]["status"] == "below_fixed"
        assert "fixed_ranges" not in answer and versions.all_on_fixed(answer) is False


def test_versions_on_assets_reads_not_affected_as_its_best_status() -> None:
    resolver = inventory_rows.FixResolver(None, None, (), ranges=versions.signal_fix_ranges(EVIDENCES))
    assert resolver.known
    assert resolver.status("3.1.5", None) == (inventory_rows.NOT_AFFECTED, None)
    assert resolver.status("unknown", None) == ("not_comparable", None)
    verdict, _why, _runs = inventory_rows.asset_verdict(
        [("3.1.5", inventory_rows.NOT_AFFECTED, None), ("10.2.6", "below_fixed", None)], highest=False
    )
    assert verdict == "below_fixed"


def test_affected_assets_card_reads_the_same_ranges_as_running_versions() -> None:
    """UX r4 B1 on #4372: the Affected assets card says what Running versions says for each asset."""
    rows = [
        {"name": name, "asset_id": name, "vendor": "", "product": "next", "version": v, "sources": ["github"]}
        for name, v in (("vpn-gw-01", "10.2.8"), ("fs-paris-01", "3.1.5"), ("web-01", "10.2.6"), ("docs-01", "11.0.10"))
    ]
    by_asset = inventory_rows.versions_on_assets(
        rows, product_label="next", fixed_version="11.0.10", fixed_ranges=versions.signal_fix_ranges(EVIDENCES)
    )
    assert {name: entry["status"] for name, entry in by_asset.items()} == {
        "vpn-gw-01": inventory_rows.NOT_AFFECTED,
        "fs-paris-01": inventory_rows.NOT_AFFECTED,
        "web-01": "below_fixed",
        "docs-01": "fixed",
    }
    # No range: the single-fix comparison is unchanged.
    plain = inventory_rows.versions_on_assets(rows, product_label="next", fixed_version="11.0.10")
    assert plain["fs-paris-01"]["status"] == "below_fixed"
