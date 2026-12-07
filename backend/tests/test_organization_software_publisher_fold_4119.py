# SPDX-License-Identifier: Apache-2.0

"""#4119: one product synced as one software whatever the vendor its sources write (pure half).

Intune wrote ``Google LLC`` / ``Google Chrome`` and another source an empty vendor for the same
product: two software records each held part of the installations, so a version or exposure count
read on one of them was short.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, cast

from app.services import organization_software_store as sw


def _inst(vendor: str, product: str, version: str, source: str) -> dict[str, Any]:
    return {"vendor": vendor, "product": product, "version": version, "sources": [source]}


def test_a_company_form_and_an_empty_vendor_sync_into_one_software() -> None:
    rows = sw.software_rows(
        [
            _inst("", "Google Chrome", "131.0", "defender"),
            _inst("Google LLC", "Google Chrome", "159.0", "intune"),
            _inst("Google, LLC", "Google Chrome", "159.0", "sbom"),
        ]
    )
    assert set(rows) == {("google", "google chrome", "")}
    chrome = rows[("google", "google chrome", "")]
    assert set(chrome.versions) == {"131.0", "159.0"}
    assert chrome.sources == {"defender", "intune", "sbom"}
    assert chrome.raw_keys == {
        ("", "google chrome", ""),
        ("google llc", "google chrome", ""),
        ("google, llc", "google chrome", ""),
    }


def test_two_publishers_sharing_a_product_name_stay_two_software() -> None:
    rows = sw.software_rows(
        [
            _inst("Acme Corp", "Agent", "1.0", "intune"),
            _inst("Globex", "Agent", "2.0", "intune"),
            _inst("", "Agent", "3.0", "sbom"),
        ]
    )
    # An empty vendor cannot be given to one of two publishers: it stays its own software.
    assert set(rows) == {("acme", "agent", ""), ("globex", "agent", ""), ("", "agent", "")}


def test_an_empty_vendor_never_joins_another_ecosystem() -> None:
    rows = sw.software_rows(
        [
            {"vendor": "", "product": "tar", "version": "7", "purl": "pkg:npm/tar@7"},
            {"vendor": "GNU", "product": "tar", "version": "1.35"},
        ]
    )
    assert set(rows) == {("", "tar", "npm"), ("gnu", "tar", "")}


def test_the_display_name_reads_the_publisher_without_its_company_form() -> None:
    assert sw.display_name("Google LLC", "Google Chrome") == "Google Chrome"
    assert sw.display_name("Google LLC", "Chrome") == "Google LLC Chrome"
    assert sw.display_name("Microsoft", "Microsoft Teams") == "Microsoft Teams"
    assert sw.display_name("F5", "nginx") == "F5 nginx"


def _record(vendor_key: str, origin: str = "synced", created: int = 1, cpe_override: str = "") -> Any:
    return SimpleNamespace(
        id=uuid.uuid4(),
        vendor_key=vendor_key,
        product_key="google chrome",
        ecosystem="",
        origin=origin,
        created_at=datetime(2026, 11, created, tzinfo=UTC),
        cpe_override=cpe_override,
    )


def test_stored_twins_merge_into_the_record_of_the_known_vendor() -> None:
    empty, llc = _record("", created=1), _record("google llc", created=2)
    alias = sw.fold_software_keys([("", "google chrome", ""), ("google llc", "google chrome", "")])
    stored, twins = sw.fold_stored_records(cast(Any, [empty, llc]), alias)
    assert stored == {("google", "google chrome", ""): llc}
    assert twins == [(empty, llc)]


def test_a_hand_typed_record_is_kept_and_never_merged_away() -> None:
    manual, synced = _record("google", origin="manual", created=3), _record("google llc", created=1)
    alias = sw.fold_software_keys([("google llc", "google chrome", ""), ("google", "google chrome", "")])
    stored, twins = sw.fold_stored_records(cast(Any, [synced, manual]), alias)
    assert stored == {("google", "google chrome", ""): manual}
    assert twins == [(synced, manual)]


def test_a_merged_twin_cpe_override_moves_to_the_kept_record() -> None:
    cpe = "cpe:2.3:a:google:chrome:*:*:*:*:*:*:*:*"
    empty, llc = _record("", created=1, cpe_override=cpe), _record("google llc", created=2)
    alias = sw.fold_software_keys([("", "google chrome", ""), ("google llc", "google chrome", "")])
    _stored, twins = sw.fold_stored_records(cast(Any, [empty, llc]), alias)
    assert twins == [(empty, llc)]
    assert llc.cpe_override == cpe


def test_the_kept_record_override_wins_over_a_twin_override() -> None:
    own, other = "cpe:2.3:a:google:chrome:*:*:*:*:*:*:*:*", "cpe:2.3:a:other:chrome:*:*:*:*:*:*:*:*"
    empty, llc = _record("", created=1, cpe_override=other), _record("google llc", created=2, cpe_override=own)
    alias = sw.fold_software_keys([("", "google chrome", ""), ("google llc", "google chrome", "")])
    sw.fold_stored_records(cast(Any, [empty, llc]), alias)
    assert llc.cpe_override == own


def test_a_second_run_finds_nothing_to_merge() -> None:
    kept = _record("google")
    alias = sw.fold_software_keys([("google", "google chrome", "")])
    stored, twins = sw.fold_stored_records(cast(Any, [kept]), alias)
    assert stored == {("google", "google chrome", ""): kept} and twins == []
