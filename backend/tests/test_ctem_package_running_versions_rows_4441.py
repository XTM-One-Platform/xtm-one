# SPDX-License-Identifier: Apache-2.0

"""#4441: the rows of a package case's Running versions never contradict the case's upgrade target.

One repository runs an npm package at 10.11.0, 12.0.1, 12.1.0 and 13.2.3; two advisories say
``< 12.0.1`` (fixed in 12.0.1) and ``>= 10.10.1, <= 12.0.1`` (fixed in 12.0.2). The case targets
12.0.2. Every row names the lockfile; the rows below name their advisories and a fix that is not
itself vulnerable; the rows past the target are fixed and name no per-row fix.
"""

from __future__ import annotations

from typing import Any

from app.services.ctem.assets import case_versions as versions
from app.services.ctem.assets import inventory_rows

MANIFEST = {"manifest_path": "yarn.lock", "scope": "runtime"}
EVIDENCES: list[dict[str, Any]] = [
    {
        "affected_package": "pkg",
        "vulnerable_range": "< 12.0.1",
        "fixed_version": "12.0.1",
        "cve_id": "CVE-2026-0001",
        "ghsa_id": "GHSA-aaaa-aaaa-aaaa",
        **MANIFEST,
    },
    {
        "affected_package": "pkg",
        "vulnerable_range": ">= 10.10.1, <= 12.0.1",
        "fixed_version": "12.0.2",
        "ghsa_id": "GHSA-bbbb-bbbb-bbbb",
        **MANIFEST,
    },
]


def _answer(*seen: str) -> dict[str, Any]:
    rows = [
        {"vendor": "", "product": "pkg", "version": v, "asset_ids": ["repo-1"], "sources": ["github"]} for v in seen
    ]
    answer = versions.running_versions(
        rows, product_label="pkg", fixed_version="12.0.2", fixed_ranges=versions.signal_fix_ranges(EVIDENCES)
    )
    assert answer is not None
    return answer


def test_every_row_names_the_manifest_and_the_target_is_stated_once() -> None:
    answer = _answer("10.11.0", "12.0.1", "12.1.0", "13.2.3")
    rows = {r["version"]: r for r in answer["versions"]}
    assert answer["upgrade_target"] == "12.0.2"
    for version in ("10.11.0", "12.0.1", "12.1.0", "13.2.3"):
        assert rows[version]["manifests"] == [MANIFEST], version


def test_rows_below_name_their_advisories_and_a_fix_no_range_covers() -> None:
    rows = {r["version"]: r for r in _answer("10.11.0", "12.0.1", "12.1.0", "13.2.3")["versions"]}
    assert rows["10.11.0"]["status"] == "below_fixed"
    assert rows["10.11.0"]["advisories"] == ["CVE-2026-0001", "GHSA-bbbb-bbbb-bbbb"]
    # 12.0.1 is itself inside the second range: the row names 12.0.2, never a fix another row reads below it.
    assert rows["10.11.0"]["fixed_version"] == "12.0.2"
    assert rows["12.0.1"]["status"] == "below_fixed"
    assert rows["12.0.1"]["advisories"] == ["GHSA-bbbb-bbbb-bbbb"]
    assert rows["12.0.1"]["fixed_version"] == "12.0.2"


def test_rows_past_the_target_are_fixed_and_name_no_fix_of_their_own() -> None:
    answer = _answer("10.11.0", "12.0.1", "12.1.0", "13.2.3")
    rows = {r["version"]: r for r in answer["versions"]}
    for version in ("12.1.0", "13.2.3"):
        assert rows[version]["status"] == "fixed", version
        assert "fixed_version" not in rows[version] and "advisories" not in rows[version], version
    assert answer["assets_below_fixed"] == 1
    # The closing rule is unchanged: one asset below keeps the case open.
    assert versions.all_on_fixed(answer) is False
    assert versions.all_on_fixed(_answer("12.1.0", "13.2.3")) is True


def test_no_row_names_a_fix_lower_than_its_version_beside_a_passing_status() -> None:
    for row in _answer("10.11.0", "12.0.1", "12.1.0", "13.2.3")["versions"]:
        if row.get("status") in ("fixed", inventory_rows.NOT_AFFECTED):
            assert "fixed_version" not in row, row["version"]
