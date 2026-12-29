# SPDX-License-Identifier: Apache-2.0

"""#5293: a vulnerability finding names the software it hits.

The Finding column read ``CVE-2026-74985 151.0.0.0``: the reader's evidence named the software
(Defender's vendor and software, a dependency's package) and the finding dropped it. The finding
keeps ``software_vendor`` and ``software_product``; its main value reads the CVE, the software and the
installed version, and a search on the software name finds it.
"""

from __future__ import annotations

import uuid
from typing import Any

from app.services import exposure_findings as ef
from app.services.ctem.sources import code_findings as code
from app.services.software_names import display_software


def _defender_row(**over: Any) -> ef.FindingRow:
    finding = {
        "external_id": "dev-1:CVE-2026-74985:google/chrome",
        "cve_id": "CVE-2026-74985",
        "vendor": "google",
        "product": "chrome",
        "version": "151.0.0.0",
        "severity": "High",
        "recommended_update": "Update Chrome to 152",
        "device_id": "dev-1",
        "device_name": "LAPT-1",
        "identity_keys": ["dev-1"],
    } | over
    fields = code.defender_signal_fields(finding)
    assert fields is not None
    row = ef.from_signal_fields(fields, asset_key="dev-1", trigger_path="new_vulnerability")
    assert row is not None
    return row


def test_a_defender_finding_keeps_the_vendor_and_software_it_hits() -> None:
    row = _defender_row()
    assert row.software_vendor == "google"
    assert row.software_product == "chrome"
    values = row.values()
    assert values["software_vendor"] == "google"
    assert values["software_product"] == "chrome"


def test_the_main_value_keeps_the_cve_when_the_software_column_names_it() -> None:
    """Sam, 13 Dec 2026: the software has its own column; the Finding column never repeats it."""
    row = _defender_row()
    assert row.stored_main_value() == "CVE-2026-74985"
    assert row.values()["main_value"] == "CVE-2026-74985"


def test_a_cve_without_software_keeps_its_version() -> None:
    assert ef.main_value({"finding_key": "CVE-2024-0001"}) == "CVE-2024-0001"
    assert ef.main_value({"finding_key": "CVE-2024-0001", "installed_version": "1.2"}) == "CVE-2024-0001 1.2"
    assert (
        ef.main_value({"finding_key": "CVE-2024-0001", "software_product": "openssl", "installed_version": "1"})
        == "CVE-2024-0001"
    )


def test_a_package_keeps_its_ecosystem_and_purl() -> None:
    assert ef.software_ecosystem({"ecosystem": "NPM"}) == "npm"
    assert ef.software_ecosystem({"purl": "pkg:pypi/requests@2.0.0"}) == "pypi"
    assert ef.software_ecosystem({}) == ""
    fields = {
        "external_id": "x",
        "ref": "lodash",
        "evidence": {
            "cve_id": "CVE-2021-23337",
            "affected_package": "lodash",
            "purl": "pkg:npm/lodash@4.17.20",
            "assets": ["org/repo"],
        },
    }
    row = ef.from_signal_fields(fields, asset_key="org/repo", trigger_path="new_vulnerability")
    assert row is not None
    assert (row.software_product, row.software_ecosystem, row.software_purl) == (
        "lodash",
        "npm",
        "pkg:npm/lodash@4.17.20",
    )
    assert row.values()["software_ecosystem"] == "npm"


def test_the_software_column_sorts_on_the_server() -> None:
    from app.services import exposure_finding_assets as efa

    assert "software" in ef.SOURCE_SORT_KEYS
    assert "software" in efa.SORT_KEYS
    sort_sql = str(ef.software_sort_column())
    assert "software_product" in sort_sql
    # The column shows the vendor-led name (``Google Chrome``): the sort leads with the vendor too.
    assert "software_vendor" in sort_sql
    assert sort_sql.index("software_vendor") < sort_sql.rindex("software_product")


def test_a_dependency_finding_names_its_package() -> None:
    assert ef.software_product({"affected_package": "lodash"}) == "lodash"
    assert ef.software_product({"software": ["Microsoft Edge"], "affected_package": "x"}) == "Microsoft Edge"
    assert ef.software_product({"software": [" "], "affected_package": "lodash"}) == "lodash"
    assert ef.software_product({}) == ""


def test_the_api_row_carries_the_software() -> None:
    row = _defender_row()
    stored = type("Row", (), {})()
    for key, value in row.values().items():
        setattr(stored, key, value)
    for key in ("id", "source_provider", "source_kind", "integration_id", "state", "external_id"):
        setattr(stored, key, getattr(stored, key, None) or "x")
    for key in ("first_seen_at", "last_seen_at", "fixed_at", "last_used_at"):
        setattr(stored, key, None)
    out = ef.to_dict(stored)
    assert out["software_vendor"] == "google"
    assert out["software_product"] == "chrome"
    assert out["main_value"] == "CVE-2026-74985"
    assert out["software"] == "Google Chrome"


def test_a_lower_case_software_id_reads_as_its_name() -> None:
    """Defender names software by lower-case ids: the Finding column reads them as words (Sam, 13 Dec 2026)."""
    assert display_software("google", "chrome") == "Google Chrome"
    assert display_software("videolan", "vlc_media_player") == "Videolan VLC Media Player"
    assert display_software("microsoft", "microsoft_edge") == "Microsoft Edge"
    assert display_software("oracle", "jdk") == "Oracle JDK"
    assert display_software("Microsoft Corporation", "Microsoft Teams") == "Microsoft Teams"
    assert display_software("Mozilla", "Firefox") == "Mozilla Firefox"


def test_a_package_without_vendor_keeps_its_spelling() -> None:
    assert display_software(None, "lodash") == "lodash"
    assert display_software("", "@babel/core") == "@babel/core"
    assert display_software("google", "") == ""


def test_a_search_on_the_software_name_matches_the_finding() -> None:
    clauses = ef.filter_clauses(uuid.uuid4(), ef.FindingFilter(query="Chrome"))
    sql = " ".join(str(c) for c in clauses)
    assert "software_product" in sql
    assert "software_vendor" in sql
