# SPDX-License-Identifier: Apache-2.0

"""The inventory source catalog says what the tables it replaces said on main 2aa0e6d1 (#6761).

The expected values are written out: they are the stored keys, the dialog's order and the merge ranks that
no refactor may change.
"""

from __future__ import annotations

from app.services.inventory.connectors.reading import SourceReader
from app.services.inventory.connectors.registry import reader_of
from app.services.inventory.source_catalog import INVENTORY_SOURCES, inventory_source, sources_of

ASSETS = [
    "openaev",
    "opencti",
    "opencrq",
    "intune",
    "defender",
    "tanium",
    "crowdstrike",
    "servicenow",
    "github",
    "gitlab",
    "wiz",
    "aws",
    "azure",
    "runzero",
    "gcp",
    "tenable",
    "qualys",
    "rapid7",
    "kubernetes",
    "entra",
    "okta",
    "prisma_cloud",
    "sentinelone",
    "snyk",
]
ASSET_GROUPS = [
    "openaev",
    "intune",
    "tanium",
    "crowdstrike",
    "servicenow",
    "wiz",
    "aws",
    "azure",
    "gcp",
    "tenable",
    "qualys",
    "rapid7",
    "kubernetes",
    "sentinelone",
    "prisma_cloud",
    "runzero",
]
CLASSES = {
    "mdm": {"intune", "tanium"},
    "edr": {"defender", "crowdstrike", "sentinelone"},
    "cmdb": {"servicenow", "runzero"},
    "scm": {"github", "gitlab", "snyk"},
    "cspm": {"wiz", "aws", "azure", "gcp", "kubernetes", "prisma_cloud"},
    "vm": {"tenable", "qualys", "rapid7"},
    "idp": {"entra", "okta"},
    "": {"openaev", "opencti", "opencrq"},
}
WRITES_SOFTWARE = set(
    [
        "intune",
        "defender",
        "tanium",
        "github",
        "gitlab",
        "wiz",
        "aws",
        "azure",
        "gcp",
        "tenable",
        "kubernetes",
        "sentinelone",
        "runzero",
        "snyk",
    ]
)
CATEGORIES = {
    "host": (
        "aws azure crowdstrike defender gcp intune prisma_cloud qualys rapid7 runzero sentinelone servicenow tanium "
        "tenable wiz"
    ),
    "container_workload": "aws azure gcp kubernetes prisma_cloud snyk wiz",
    "cloud_resource": "aws azure gcp prisma_cloud wiz",
    "web_application": "azure gcp",
    "network_device": "aws azure gcp prisma_cloud runzero servicenow tenable",
    "mobile_device": ("crowdstrike defender intune qualys rapid7 runzero sentinelone servicenow tanium tenable"),
    "iot_ot_device": "runzero",
    "identity": "entra okta",
    "source_code": "github gitlab snyk",
}


def test_each_section_lists_its_sources_in_the_order_of_the_dialog() -> None:
    assert list(sources_of("assets")) == ASSETS
    assert list(sources_of("asset_groups")) == ASSET_GROUPS
    assert sources_of("software") == ("openaev",)
    assert sources_of("primary_assets") == ("opencrq",)
    assert sources_of("pirs") == ("opencti",)
    assert sources_of("unknown") == ()


def test_each_source_keeps_its_rank_class() -> None:
    found: dict[str, set[str]] = {}
    for source in INVENTORY_SOURCES:
        found.setdefault(source.source_class, set()).add(source.key)
    assert found == CLASSES


def test_the_sources_that_write_software_and_each_category() -> None:
    assert {source.key for source in INVENTORY_SOURCES if source.writes_software} == WRITES_SOFTWARE
    found: dict[str, list[str]] = {}
    for source in INVENTORY_SOURCES:
        for category in source.categories:
            found.setdefault(category, []).append(source.key)
    assert {category: sorted(keys) for category, keys in found.items()} == {
        category: keys.split() for category, keys in CATEGORIES.items()
    }


def test_each_source_has_a_reader() -> None:
    for source in INVENTORY_SOURCES:
        assert isinstance(reader_of(source.key), SourceReader), source.key


def test_a_source_is_found_by_its_key_however_it_is_typed() -> None:
    source = inventory_source(" OpenCTI ")
    assert source is not None and source.key == "opencti"
    assert inventory_source("manual") is None
    assert inventory_source("") is None
