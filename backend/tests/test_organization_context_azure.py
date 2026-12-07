# SPDX-License-Identifier: Apache-2.0

"""Azure as an inventory source (#3928, slice 1b): mapping and reads on recorded Resource Graph answers."""

from __future__ import annotations

from typing import Any

import pytest

from app.services import organization_context_azure as azure
from app.services import organization_context_import as imp
from app.services import organization_context_wiz as wiz
from app.services.organization_asset_identity import BUILTIN_SOURCE_CLASSES, dedupe_section
from app.services.organization_asset_store import ENDPOINT_SOFTWARE_FORMATS
from app.services.organization_context import AssetEntry, AssetGroupEntry
from app.services.organization_context_sources import DISPLAY_NAMES

TOKEN = "tenant-1||client-1||secret-1"
SUB = "00000000-0000-0000-0000-000000000001"
VM_ID = f"/subscriptions/{SUB}/resourceGroups/web/providers/Microsoft.Compute/virtualMachines/web-01"

RESOURCES: list[dict[str, Any]] = [
    {
        "id": VM_ID,
        "name": "web-01",
        "type": "microsoft.compute/virtualmachines",
        "location": "westeurope",
        "resourceGroup": "web",
        "subscriptionId": SUB,
        "tags": {"env": "prod", "owner": "team-web"},
        "osType": "Linux",
        "powerState": "PowerState/running",
    },
    {
        "id": f"/subscriptions/{SUB}/resourceGroups/data/providers/Microsoft.DBforPostgreSQL/flexibleServers/orders",
        "name": "orders",
        "type": "microsoft.dbforpostgresql/flexibleservers",
        "location": "westeurope",
        "resourceGroup": "data",
        "subscriptionId": SUB,
        "fqdn": "orders.postgres.database.azure.com",
        "publicAccess": "Disabled",
        "version": "16",
    },
    {
        "id": f"/subscriptions/{SUB}/resourceGroups/web/providers/Microsoft.Web/sites/resize",
        "name": "resize",
        "type": "microsoft.web/sites",
        "kind": "functionapp,linux",
        "subscriptionId": SUB,
        "fqdn": "resize.azurewebsites.net",
    },
    {
        "id": f"/subscriptions/{SUB}/resourceGroups/web/providers/Microsoft.Web/sites/portal",
        "name": "portal",
        "type": "microsoft.web/sites",
        "kind": "app,linux",
        "subscriptionId": SUB,
        "fqdn": "portal.azurewebsites.net",
    },
    {
        "id": f"/subscriptions/{SUB}/resourceGroups/web/providers/Microsoft.Network/loadBalancers/front",
        "name": "front",
        "type": "microsoft.network/loadbalancers",
        "subscriptionId": SUB,
        "publicFrontend": f"/subscriptions/{SUB}/resourceGroups/web/providers/Microsoft.Network/publicIPAddresses/ip",
    },
    {
        "id": f"/subscriptions/{SUB}/resourceGroups/k8s/providers/Microsoft.ContainerService/managedClusters/prod-aks",
        "name": "prod-aks",
        "type": "microsoft.containerservice/managedclusters",
        "subscriptionId": SUB,
    },
    {
        "id": f"/subscriptions/{SUB}/resourceGroups/logs/providers/Microsoft.Storage/storageAccounts/logsacct",
        "name": "logsacct",
        "type": "microsoft.storage/storageaccounts",
        "subscriptionId": SUB,
    },
]


class _Recorded:
    """Answers recorded Resource Graph pages and keeps every query."""

    def __init__(self, pages: list[list[dict[str, Any]]], error: str = "", subs: list[dict[str, Any]] | None = None):
        self.pages = pages
        self.error = error
        self.subs = subs or [{"subscriptionId": SUB, "name": "Production"}]
        self.calls: list[tuple[str, list[str], str]] = []

    async def __call__(self, query: str, subs: list[str], skip: str) -> tuple[dict[str, Any] | None, str]:
        self.calls.append((query, subs, skip))
        if self.error:
            return None, self.error
        if query.startswith("ResourceContainers"):
            return {"data": self.subs}, ""
        index = int(skip or 0)
        page: dict[str, Any] = {"data": self.pages[index]}
        if index + 1 < len(self.pages):
            page["$skipToken"] = str(index + 1)
        return page, ""


def test_azure_is_registered_on_the_inventory() -> None:
    assert "azure" in imp.SECTION_SOURCES["assets"]
    assert "azure" in imp.SECTION_SOURCES["asset_groups"]
    assert imp.SOURCE_FILTERS[("assets", "azure")] == azure.FILTERS
    assert imp.SOURCE_FILTERS[("asset_groups", "azure")] == azure.GROUP_FILTERS
    assert DISPLAY_NAMES["azure"] == "Microsoft Azure"
    assert BUILTIN_SOURCE_CLASSES["azure"] == "cspm"
    assert "azure" in ENDPOINT_SOFTWARE_FORMATS


def test_every_kind_maps_to_the_taxonomy() -> None:
    for category, subcategory in azure.RESOURCE_TAXONOMY.values():
        AssetEntry.model_validate({"name": "x", "category": category, "subcategory": subcategory})
    assert set(azure.ARM_TYPES.values()) | {"function_app"} == set(azure.RESOURCE_TAXONOMY)


def test_a_vm_maps_to_a_host_keyed_by_its_arm_id() -> None:
    vm = AssetEntry.model_validate(azure.asset_row(RESOURCES[0]))
    assert (vm.category, vm.subcategory) == ("host", "virtual_machine")
    assert vm.cloud_resource_id == VM_ID and vm.external_id == VM_ID
    assert vm.os_family == "Linux" and vm.status == "active" and vm.environment == "production"
    assert {
        "azure:virtual_machine",
        "cloud:azure",
        "region:westeurope",
        f"subscription:{SUB}",
        "resource_group:web",
    } <= set(vm.tags)


def test_a_vm_read_from_azure_and_from_wiz_is_one_asset() -> None:
    azure_row = azure.asset_row(RESOURCES[0])
    wiz_row = wiz.asset_row(
        {"id": "wiz-vm-1", "name": "web-01", "type": "VIRTUAL_MACHINE", "properties": {"providerUniqueId": VM_ID}}
    )
    [canonical] = dedupe_section("assets", [azure_row, wiz_row])
    assert canonical.sources == ["azure", "wiz"]
    assert canonical.explanation().startswith("merged on cloud resource id")


def test_databases_apps_and_exposure() -> None:
    db = AssetEntry.model_validate(azure.asset_row(RESOURCES[1]))
    assert (db.subcategory, db.internet_facing, db.fqdn) == ("database", "no", "orders.postgres.database.azure.com")
    assert azure.asset_software(RESOURCES[1]) == [{"vendor": "", "product": "PostgreSQL", "version": "16"}]
    fn = AssetEntry.model_validate(azure.asset_row(RESOURCES[2]))
    assert fn.subcategory == "serverless_function" and fn.internet_facing == "yes"
    app = AssetEntry.model_validate(azure.asset_row(RESOURCES[3]))
    assert (app.category, app.subcategory) == ("web_application", "web_service")
    lb = AssetEntry.model_validate(azure.asset_row(RESOURCES[4]))
    assert lb.subcategory == "load_balancer" and lb.internet_facing == "yes"
    assert azure.asset_row({"id": "", "type": "microsoft.compute/virtualmachines"}) == {}
    assert azure.asset_row({"id": VM_ID, "type": "microsoft.keyvault/vaults"}) == {}


def test_filters_default_to_every_kind_and_every_subscription() -> None:
    assert azure.resource_kinds({}) == list(azure.RESOURCE_TAXONOMY)
    assert azure.resource_kinds({"azure_type": ["AKS_CLUSTER", "nope"]}) == ["aks_cluster"]
    assert azure.subscriptions({}) == []
    assert azure.subscriptions({"subscriptions": f"{SUB.upper()}, {SUB}"}) == [SUB]
    query = azure.assets_query(["function_app"])
    assert "'microsoft.web/sites'" in query and "virtualmachines" not in query


@pytest.mark.asyncio
async def test_read_assets_pages_through_resource_graph() -> None:
    graph = _Recorded([RESOURCES[:4], RESOURCES[4:]])
    read = await azure.read_assets(TOKEN, {}, limit=100, graph=graph)
    assert read.error is None and read.total == 7 and not read.truncated
    assert [c[2] for c in graph.calls] == ["", "1"]
    assert read.software[RESOURCES[1]["id"]][0]["product"] == "PostgreSQL"
    for row in read.rows:
        AssetEntry.model_validate(row)


@pytest.mark.asyncio
async def test_picked_kinds_subscriptions_and_limit() -> None:
    graph = _Recorded([RESOURCES])
    read = await azure.read_assets(TOKEN, {"azure_type": "app_service", "subscriptions": SUB}, limit=1, graph=graph)
    assert graph.calls[0][1] == [SUB]
    assert read.total == 1 and read.rows[0]["name"] == "portal"


@pytest.mark.asyncio
async def test_a_refused_read_fails_so_nothing_is_retired() -> None:
    read = await azure.read_assets(TOKEN, {}, limit=100, graph=_Recorded([], error="HTTP 403"))
    assert read.error and "Reader role" in read.error and read.rows == []


@pytest.mark.asyncio
async def test_no_credential_is_said() -> None:
    read = await azure.read_assets("tenant||||", {}, limit=10)
    assert read.error == azure.no_token_message()


@pytest.mark.asyncio
async def test_subscription_groups_hold_their_resources() -> None:
    read = await azure.read_groups(TOKEN, {}, limit=10, graph=_Recorded([RESOURCES]))
    assert read.error is None and len(read.rows) == 1
    group = AssetGroupEntry.model_validate(read.rows[0])
    assert group.name == "Azure subscription Production" and group.external_id == f"azure:subscription:{SUB}"
    assert len(read.members[f"azure:subscription:{SUB}"]) == 7
    empty = await azure.read_groups(TOKEN, {"search": "nothing"}, limit=10, graph=_Recorded([RESOURCES]))
    assert empty.rows == []
