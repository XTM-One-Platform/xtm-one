"""CTEM reconcile: product identity before a bare-name match (#2036).

Only a field known on BOTH sides rejects a match; with nothing known beyond
the name, the bare name still matches. No DB / network: pure functions.
"""

from __future__ import annotations

from typing import Any

import pytest

from app.models.organization_asset import OrganizationAsset, OrganizationAssetSoftware
from app.services.ctem.assets import inventory_rows
from app.services.ctem.assets import product_identity as identity
from app.services.ctem.reporting import metrics_collector as collector
from app.services.inventory import software_store as sw

MINIO_SERVER = {"name": "minio", "vendor": "minio", "cpe": "cpe:2.3:a:minio:minio:*:*:*:*:*:*:*:*"}
ES_SERVER = {
    "name": "elasticsearch",
    "vendor": "elastic",
    "cpe": "cpe:2.3:a:elasticsearch:elasticsearch:1.4.2:*:*:*:*:*:*:*",
}
AUTODESK_INSTALLER = {"name": "installer", "cpe": "cpe:2.3:a:autodesk:installer:*:*:*:*:*:windows:*:*"}
ORION_WINDOWS = {"name": "orion", "cpe": "cpe:2.3:a:solarwinds:orion:2020.2:*:*:*:*:windows:*:*"}


def _entry(product: str, **fields: Any) -> dict[str, Any]:
    software = {"vendor": "", "product": product, "cpe": "", "versions": [], **fields}
    return sw.matcher_entries([software])[0]


@pytest.mark.parametrize(
    "entry",
    [
        _entry("minio", purl="pkg:pypi/minio", versions=["7.2.7"]),
        _entry("minio", vendor="minio", purl="pkg:pypi/minio", versions=["7.2.7"]),
        _entry("minio", vendor="io.minio", purl="pkg:maven/io.minio/minio", versions=["8.5.7"]),
    ],
)
def test_a_python_or_java_package_never_matches_the_minio_server(entry: dict[str, Any]) -> None:
    assert collector._stack_matches(MINIO_SERVER, [entry]) is None


def test_the_elasticsearch_client_never_matches_the_server() -> None:
    entry = _entry("elasticsearch", purl="pkg:pypi/elasticsearch@9.4.1", versions=["9.4.1"])
    assert collector._stack_matches(ES_SERVER, [entry]) is None
    # The same package known to OpenCTI by its purl still matches.
    assert collector._stack_matches(
        {"name": "elasticsearch", "x_opencti_purl": "pkg:pypi/elasticsearch@9.4.1"}, [entry]
    )


def test_a_package_matches_a_cpe_naming_its_ecosystem() -> None:
    entry = _entry("requests", purl="pkg:pypi/requests")
    node = {"name": "requests", "cpe": "cpe:2.3:a:python:requests:2.31.0:*:*:*:*:python:*:*"}
    assert collector._stack_matches(node, [entry]) == "requests"


def test_a_windows_only_product_never_matches_software_running_only_on_macos() -> None:
    installer = _entry("Installer", versions=["6.2.0"], os_families=["macOS"])
    orion = _entry("Orion", versions=["1.1"], os_families=["macOS"])
    assert collector._stack_matches(AUTODESK_INSTALLER, [installer]) is None
    assert collector._stack_matches(ORION_WINDOWS, [orion]) is None
    on_windows = _entry("Orion", os_families=["Windows"])
    assert collector._stack_matches(ORION_WINDOWS, [on_windows]) == "Orion"


def test_two_known_cpes_of_different_products_never_match() -> None:
    entry = _entry("Installer", cpe="cpe:2.3:a:apple:installer:*:*:*:*:*:*:*:*")
    assert collector._stack_matches(AUTODESK_INSTALLER, [entry]) is None


def test_a_name_only_software_still_matches_by_name() -> None:
    """Sam, 25 Nov 2026: unknown CPE, purl, vendor or OS keeps the bare-name match."""
    bare = _entry("Orion", versions=["1.1"])
    assert bare["purl"] == "" and bare["os_families"] == []
    assert collector._stack_matches(ORION_WINDOWS, [bare]) == "Orion"
    assert collector._stack_matches({"name": "orion"}, [bare]) == "Orion"
    assert collector._stack_matches(MINIO_SERVER, [_entry("minio")]) == "minio"


def test_a_field_known_on_one_side_only_never_rejects() -> None:
    on_macos = _entry("Orion", os_families=["macOS"])
    assert collector._stack_matches({"name": "orion", "vendor": "solarwinds"}, [on_macos]) == "Orion"


@pytest.mark.parametrize("purl", ["pkg:pypi/minio", "pkg:maven/io.minio/minio"])
def test_a_package_never_matches_a_name_only_software_2375(purl: str) -> None:
    """#2375: the MinIO SDK of a repository never opens a MinIO server case on the bare name."""
    package = _entry("minio", purl=purl, versions=["7.2.20"])
    node = {"name": "minio", "cpe": "", "x_opencti_purl": ""}
    assert identity.conflict(package, node) == "ecosystem"
    assert collector._stack_matches(node, [package]) is None
    assert collector._stack_matches({"name": "minio"}, [package]) is None
    # An entry with no identity of its own keeps the bare-name fallback.
    assert collector._stack_matches(node, [_entry("minio", versions=["7.2.20"])]) == "minio"
    # A distribution package is no language ecosystem and keeps it too.
    assert (
        collector._stack_matches({"name": "openssl"}, [_entry("openssl", purl="pkg:deb/debian/openssl")]) == "openssl"
    )


def test_os_families_is_empty_when_one_asset_reports_none() -> None:
    assert identity.os_families(["macOS", "macOS", "Windows"]) == ["Windows", "macOS"]
    assert identity.os_families(["macOS", None]) == []
    assert identity.os_families([]) == []


def test_cpe_and_purl_fields() -> None:
    assert identity.purl_fields("pkg:maven/io.minio/minio@8.5.7?type=jar") == ("maven", "io.minio/minio")
    assert identity.ecosystem("pkg:deb/debian/openssl@3.0") is None
    assert identity.platform_of("cpe:2.3:o:microsoft:windows_10:*:*:*:*:*:*:*:*") == "Windows"
    assert identity.platform_of("cpe:2.3:a:autodesk:installer:*:*:*:*:*:windows:*:*") == "Windows"
    assert identity.platform_of("cpe:2.3:a:minio:minio:*:*:*:*:*:*:*:*") is None


@pytest.mark.parametrize(
    "node_purl",
    ["pkg:npm/%40babel/core@7.24.0", "pkg:npm/@babel/core", "pkg:npm/@babel/core@7.24.0", "pkg:NPM/%40Babel/Core"],
)
def test_an_encoded_and_an_unencoded_scope_are_the_same_package(node_purl: str) -> None:
    assert identity.purl_fields(node_purl) == ("npm", "@babel/core")
    entry = {"vendor": None, "cpe": None, "purl": "pkg:npm/@babel/core@7.23.0"}
    assert identity.conflict(entry, {"vendor": None, "cpe": None, "x_opencti_purl": node_purl}) is None


def test_an_os_case_reads_no_package_row_and_no_asset_of_another_os() -> None:
    """The windows case: a repository's ``windows`` crate and a macOS laptop never run Windows."""
    purl, platform = OrganizationAssetSoftware.purl, OrganizationAsset.fields["os_family"]["value"].astext
    assert inventory_rows.os_case_rows(purl, platform, None) == []
    rows = inventory_rows.os_case_rows(purl, platform, "Windows")
    sql = " ".join(str(c) for c in rows)
    assert len(rows) == 2
    assert "organization_asset_software.purl" in sql and "organization_assets.fields" in sql and "IS NULL" in sql
