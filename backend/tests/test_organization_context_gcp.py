# SPDX-License-Identifier: Apache-2.0

"""Google Cloud as an inventory source (#3928, slice 1c): mapping and reads on recorded Cloud Asset answers."""

from __future__ import annotations

import json
from typing import Any

import pytest

from app.integrations.providers import gcp_cloud as gc
from app.services import organization_context_gcp as gcp
from app.services import organization_context_import as imp
from app.services import organization_context_wiz as wiz
from app.services.organization_asset_identity import BUILTIN_SOURCE_CLASSES, dedupe_section
from app.services.organization_asset_store import ENDPOINT_SOFTWARE_FORMATS
from app.services.organization_context import AssetEntry, AssetGroupEntry
from app.services.organization_context_sources import DISPLAY_NAMES

KEY = json.dumps({"type": "service_account", "project_id": "shop-prod", "client_email": "a@b", "private_key": "k"})
TOKEN = f"organizations/1234||{KEY}"
VM = "//compute.googleapis.com/projects/shop-prod/zones/europe-west1-b/instances/web-01"

RESOURCES: list[dict[str, Any]] = [
    {
        "name": VM,
        "assetType": "compute.googleapis.com/Instance",
        "project": "projects/111",
        "displayName": "web-01",
        "location": "europe-west1-b",
        "labels": {"env": "prod", "owner": "team-web"},
        "state": "RUNNING",
        "additionalAttributes": {"externalIPs": ["34.1.2.3"], "internalIPs": ["10.0.0.2"]},
    },
    {
        "name": "//cloudsql.googleapis.com/projects/shop-prod/instances/orders",
        "assetType": "sqladmin.googleapis.com/Instance",
        "project": "projects/111",
        "displayName": "orders",
        "location": "europe-west1",
        "state": "RUNNABLE",
        "additionalAttributes": {"databaseVersion": "POSTGRES_16"},
    },
    {
        "name": "//container.googleapis.com/projects/shop-prod/locations/europe-west1/clusters/apps",
        "assetType": "container.googleapis.com/Cluster",
        "project": "projects/111",
        "displayName": "apps",
    },
    {
        "name": "//run.googleapis.com/projects/shop-prod/locations/europe-west1/services/portal",
        "assetType": "run.googleapis.com/Service",
        "project": "projects/222",
        "displayName": "portal",
    },
    {
        "name": "//compute.googleapis.com/projects/shop-prod/regions/europe-west1/forwardingRules/edge",
        "assetType": "compute.googleapis.com/ForwardingRule",
        "project": "projects/111",
        "displayName": "edge",
        "additionalAttributes": {"loadBalancingScheme": "EXTERNAL_MANAGED"},
    },
    {
        "name": "//storage.googleapis.com/shop-exports",
        "assetType": "storage.googleapis.com/Bucket",
        "project": "projects/111",
        "displayName": "shop-exports",
    },
]
PROJECTS: list[dict[str, Any]] = [
    {
        "name": "//cloudresourcemanager.googleapis.com/projects/111",
        "assetType": gcp.PROJECT_TYPE,
        "project": "projects/111",
        "displayName": "Shop production",
        "additionalAttributes": {"projectId": "shop-prod"},
    }
]


class _Recorded:
    """Answers recorded searchAllResources pages and keeps every call."""

    def __init__(self, pages: list[list[dict[str, Any]]], error: str = ""):
        self.pages = pages
        self.error = error
        self.calls: list[tuple[list[str], str, str]] = []

    async def __call__(self, types: list[str], query: str, token: str) -> tuple[dict[str, Any] | None, str]:
        self.calls.append((types, query, token))
        if self.error:
            return None, self.error
        if types == [gcp.PROJECT_TYPE]:
            return {"results": PROJECTS}, ""
        index = int(token or 0)
        page: dict[str, Any] = {"results": self.pages[index]}
        if index + 1 < len(self.pages):
            page["nextPageToken"] = str(index + 1)
        return page, ""


def test_gcp_is_registered_on_the_inventory() -> None:
    assert "gcp" in imp.SECTION_SOURCES["assets"]
    assert "gcp" in imp.SECTION_SOURCES["asset_groups"]
    assert imp.SOURCE_FILTERS[("assets", "gcp")] == gcp.FILTERS
    assert imp.SOURCE_FILTERS[("asset_groups", "gcp")] == gcp.GROUP_FILTERS
    assert DISPLAY_NAMES["gcp"] == "Google Cloud"
    assert BUILTIN_SOURCE_CLASSES["gcp"] == "cspm"
    assert "gcp" in ENDPOINT_SOFTWARE_FORMATS


def test_every_kind_maps_to_the_taxonomy() -> None:
    for category, subcategory in gcp.RESOURCE_TAXONOMY.values():
        AssetEntry.model_validate({"name": "x", "category": category, "subcategory": subcategory})
    assert set(gcp.ASSET_TYPES.values()) == set(gcp.RESOURCE_TAXONOMY)


def test_an_instance_maps_to_a_host_keyed_by_its_full_name() -> None:
    vm = AssetEntry.model_validate(gcp.asset_row(RESOURCES[0]))
    assert (vm.category, vm.subcategory) == ("host", "virtual_machine")
    assert vm.cloud_resource_id == VM and vm.external_id == VM
    assert vm.status == "active" and vm.internet_facing == "yes" and vm.environment == "production"
    assert {"gcp:compute_instance", "cloud:gcp", "region:europe-west1-b", "project:111"} <= set(vm.tags)


def test_a_resource_with_the_same_full_name_in_wiz_is_one_asset() -> None:
    gcp_row = gcp.asset_row(RESOURCES[0])
    wiz_row = wiz.asset_row(
        {"id": "wiz-vm-1", "name": "web-01", "type": "VIRTUAL_MACHINE", "properties": {"providerUniqueId": VM}}
    )
    [canonical] = dedupe_section("assets", [gcp_row, wiz_row])
    assert canonical.sources == ["gcp", "wiz"]


def test_databases_runs_balancers_and_software() -> None:
    db = AssetEntry.model_validate(gcp.asset_row(RESOURCES[1]))
    assert (db.category, db.subcategory, db.internet_facing) == ("cloud_resource", "database", "unknown")
    assert gcp.asset_software(RESOURCES[1]) == [{"vendor": "", "product": "PostgreSQL", "version": "16"}]
    assert gcp.asset_software({**RESOURCES[1], "additionalAttributes": {"databaseVersion": "MYSQL_8_0"}}) == [
        {"vendor": "", "product": "MySQL", "version": "8.0"}
    ]
    assert gcp.asset_software(RESOURCES[0]) == []
    run = AssetEntry.model_validate(gcp.asset_row(RESOURCES[3]))
    assert (run.category, run.subcategory) == ("web_application", "web_service")
    lb = AssetEntry.model_validate(gcp.asset_row(RESOURCES[4]))
    assert lb.subcategory == "load_balancer" and lb.internet_facing == "yes"
    assert gcp.asset_row({"name": "", "assetType": "compute.googleapis.com/Instance"}) == {}
    assert gcp.asset_row({"name": VM, "assetType": "compute.googleapis.com/Disk"}) == {}


def test_filters_default_to_every_kind() -> None:
    assert gcp.resource_kinds({}) == list(gcp.RESOURCE_TAXONOMY)
    assert gcp.resource_kinds({"gcp_type": ["GKE_CLUSTER", "nope"]}) == ["gke_cluster"]
    assert gcp.asset_types(["bucket"]) == ["storage.googleapis.com/Bucket"]
    assert gcp.asset_query({"asset_query": "labels.env:prod"}) == "labels.env:prod"


@pytest.mark.asyncio
async def test_read_assets_pages_through_cloud_asset() -> None:
    search = _Recorded([RESOURCES[:3], RESOURCES[3:]])
    read = await gcp.read_assets(TOKEN, {}, limit=100, search=search)
    assert read.error is None and read.total == 6 and not read.truncated
    assert [c[2] for c in search.calls] == ["", "1"]
    assert read.software[RESOURCES[1]["name"]][0]["product"] == "PostgreSQL"
    for row in read.rows:
        AssetEntry.model_validate(row)


@pytest.mark.asyncio
async def test_picked_kinds_query_and_limit() -> None:
    search = _Recorded([RESOURCES])
    read = await gcp.read_assets(
        TOKEN, {"gcp_type": "cloud_run", "asset_query": "labels.env:prod"}, limit=1, search=search
    )
    assert search.calls[0][:2] == (["run.googleapis.com/Service"], "labels.env:prod")
    assert read.total == 1 and read.rows[0]["name"] == "portal"


@pytest.mark.asyncio
async def test_a_refused_read_fails_so_nothing_is_retired() -> None:
    read = await gcp.read_assets(TOKEN, {}, limit=100, search=_Recorded([], error="HTTP 403"))
    assert read.error and "Cloud Asset Viewer" in read.error and read.rows == []


@pytest.mark.asyncio
async def test_no_credential_is_said() -> None:
    read = await gcp.read_assets("||", {}, limit=10)
    assert read.error == gcp.no_token_message()


@pytest.mark.asyncio
async def test_project_groups_hold_their_resources() -> None:
    read = await gcp.read_groups(TOKEN, {}, limit=10, search=_Recorded([RESOURCES]))
    assert read.error is None and len(read.rows) == 1
    group = AssetGroupEntry.model_validate(read.rows[0])
    assert group.name == "Google Cloud project Shop production" and group.external_id == "gcp:project:111"
    assert len(read.members["gcp:project:111"]) == 5
    empty = await gcp.read_groups(TOKEN, {"search": "nothing"}, limit=10, search=_Recorded([RESOURCES]))
    assert empty.rows == []


def test_the_token_splits_and_defaults_the_scope_to_the_key_project() -> None:
    assert gc.split_token(TOKEN) == ("organizations/1234", KEY)
    assert gc.split_token(f"||{KEY}") == ("projects/shop-prod", KEY)
    assert gc.scope_ok("folders/42") and not gc.scope_ok("projects/../x") and not gc.scope_ok("bad")


@pytest.mark.asyncio
async def test_an_unusable_key_is_refused_without_a_call() -> None:
    assert await gc.access_token("not json") == (None, gc.MINT_REFUSED)
    ok, message = await gc.validate_connection("organizations/1", "")
    assert not ok and "JSON key" in message


def test_reads_are_read_only_and_writes_declared() -> None:
    class _Exec:
        def register(self, *_a: Any) -> None:
            return None

    tools = {t.name: t for t in gc.build_tools(TOKEN, _Exec())}  # type: ignore[arg-type]
    reads = {"list_gcp_projects", "search_gcp_resources", "search_gcp_iam_policies"}
    writes = {"start_gcp_instance", "stop_gcp_instance", "set_gcp_instance_labels", "create_gcp_disk_snapshot"}
    assert set(tools) == reads | writes
    assert all(tools[n].read_only and not tools[n].writes for n in reads)
    assert all(tools[n].writes and not tools[n].read_only for n in writes)
