# SPDX-License-Identifier: Apache-2.0

"""Prisma Cloud as an inventory source (#3929): the mapping and the read, on recorded answers."""

from __future__ import annotations

from typing import Any

import httpx
import pytest

from app.integrations.providers import prisma_cloud as provider
from app.services import organization_context_import as imp
from app.services import organization_context_prisma as prisma
from app.services.organization_asset_identity import BUILTIN_SOURCE_CLASSES
from app.services.organization_context import AssetEntry, AssetGroupEntry
from app.services.organization_context_sources import DISPLAY_NAMES

TOKEN = "https://app2.eu.prismacloud.io||ak-id||sk-secret"

#: Recorded Asset Explorer resources (GET /v2/resource/scan_info), trimmed to the fields read.
RESOURCES: list[dict[str, Any]] = [
    {
        "id": "arn:aws:ec2:eu-west-1:111122223333:instance/i-0abc",
        "name": "web-01",
        "rrn": "rrn::instance:eu-west-1:111122223333:a1:i-0abc",
        "assetType": "EC2 Instance",
        "cloudType": "aws",
        "accountId": "111122223333",
        "accountName": "prod-aws",
        "regionName": "AWS Ireland",
        "overallPassed": False,
    },
    {
        "id": "/subscriptions/0000-1111/resourceGroups/RG/providers/Microsoft.Storage/storageAccounts/logs",
        "name": "logs",
        "rrn": "rrn::storageAccount:westeurope:0000-1111:b2:logs",
        "assetType": "Azure Storage Account",
        "cloudType": "azure",
        "accountId": "0000-1111",
        "accountName": "corp-azure",
        "regionName": "Azure West Europe",
        "overallPassed": True,
    },
    {
        "id": "projects/p1/zones/z/instances/9",
        "name": "",
        "rrn": "",
        "assetType": "GCP Compute Engine Instance",
        "cloudType": "gcp",
        "accountId": "p1",
    },
    {"name": "no id", "cloudType": "aws"},
]


def test_prisma_cloud_is_registered_on_the_inventory() -> None:
    assert "prisma_cloud" in imp.SECTION_SOURCES["assets"]
    assert imp.SOURCE_FILTERS[("assets", "prisma_cloud")] == prisma.FILTERS
    assert DISPLAY_NAMES["prisma_cloud"] == "Prisma Cloud"
    assert BUILTIN_SOURCE_CLASSES["prisma_cloud"] == "cspm"


def test_every_rule_maps_to_the_taxonomy() -> None:
    for _needles, (category, subcategory) in prisma.TYPE_RULES:
        AssetEntry.model_validate({"name": "x", "category": category, "subcategory": subcategory})
    assert prisma.asset_taxonomy("Something new") == ("cloud_resource", "cloud_other")
    assert prisma.asset_taxonomy("AWS EKS Cluster") == ("container_workload", "kubernetes_cluster")
    assert prisma.asset_taxonomy("AWS RDS Instance") == ("cloud_resource", "database")


def test_a_secret_is_key_management_not_a_registry() -> None:
    # ``ecr`` is a substring of ``secret``: the key-management rule must win.
    assert prisma.asset_taxonomy("AWS Secrets Manager Secret") == ("cloud_resource", "secrets_key_mgmt")
    assert prisma.asset_taxonomy("Azure Key Vault Secret") == ("cloud_resource", "secrets_key_mgmt")
    assert prisma.asset_taxonomy("AWS ECR Repository") == ("cloud_resource", "container_registry")


def test_an_aws_instance_keeps_its_arn_as_the_cloud_key() -> None:
    row = AssetEntry.model_validate(prisma.asset_row(RESOURCES[0]))
    assert (row.category, row.subcategory) == ("host", "virtual_machine")
    assert row.source == "prisma_cloud" and row.name == "web-01"
    assert row.external_id == RESOURCES[0]["rrn"]
    assert row.cloud_resource_id == RESOURCES[0]["id"]
    assert {"cloud:aws", "account:prod-aws", "region:AWS Ireland", "prisma:policy_failed"} <= set(row.tags)


def test_an_azure_id_is_lower_cased_and_a_gcp_one_has_no_cloud_key() -> None:
    azure = AssetEntry.model_validate(prisma.asset_row(RESOURCES[1]))
    assert azure.cloud_resource_id == str(RESOURCES[1]["id"]).lower()
    assert (azure.category, azure.subcategory) == ("cloud_resource", "storage")
    assert "prisma:policy_failed" not in azure.tags
    gcp = AssetEntry.model_validate(prisma.asset_row(RESOURCES[2]))
    assert gcp.cloud_resource_id == "" and gcp.external_id == "p1:projects/p1/zones/z/instances/9"
    assert gcp.name == "projects/p1/zones/z/instances/9"
    assert prisma.asset_row(RESOURCES[3]) == {}


def test_filters() -> None:
    assert prisma.scan_params({}) == {"scan.status": "all", "limit": str(prisma.PAGE_SIZE)}
    assert prisma.scan_params({"cloud_platform": ["Azure"]}, "tok")["cloud.type"] == "azure"
    assert "cloud.type" not in prisma.scan_params({"cloud_platform": ["AWS", "GCP"]})
    assert prisma.kept(RESOURCES[0], {"aws"}, {"prod-aws"})
    assert prisma.kept(RESOURCES[0], set(), {"111122223333"})
    assert not prisma.kept(RESOURCES[1], {"aws"}, set())


def _client(pages: list[tuple[int, Any]], seen: list[httpx.Request]) -> httpx.AsyncClient:
    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        status, body = pages[min(len(seen), len(pages)) - 1]
        return httpx.Response(status, json=body)

    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


@pytest.fixture
def logged_in(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str, str]]:
    calls: list[tuple[str, str, str]] = []

    async def fake_login(api: str, key: str, secret: str) -> tuple[str | None, str]:
        calls.append((api, key, secret))
        return "jwt-1", ""

    monkeypatch.setattr(provider, "request_prisma_token", fake_login)
    return calls


@pytest.mark.asyncio
async def test_read_assets_pages_through_the_explorer(logged_in: list[tuple[str, str, str]]) -> None:
    seen: list[httpx.Request] = []
    pages = [(200, {"resources": RESOURCES[:2], "nextPageToken": "p2"}), (200, {"resources": RESOURCES[2:]})]
    async with _client(pages, seen) as client:
        read = await prisma.read_assets(TOKEN, {}, limit=100, client=client)
    assert read.error is None and read.total == 3 and not read.truncated
    assert logged_in == [("https://api2.eu.prismacloud.io", "ak-id", "sk-secret")]
    assert str(seen[0].url).startswith("https://api2.eu.prismacloud.io/v2/resource/scan_info")
    assert seen[0].headers["x-redlock-auth"] == "jwt-1" and seen[1].url.params["pageToken"] == "p2"
    for row in read.rows:
        AssetEntry.model_validate(row)


@pytest.mark.asyncio
async def test_account_filter_and_limit(logged_in: list[tuple[str, str, str]]) -> None:
    async with _client([(200, {"resources": RESOURCES})], []) as client:
        read = await prisma.read_assets(TOKEN, {"subscription": "corp-azure, p1"}, limit=1, client=client)
    assert read.total == 2 and read.truncated and len(read.rows) == 1


@pytest.mark.asyncio
async def test_a_refused_read_fails_so_nothing_is_retired(logged_in: list[tuple[str, str, str]]) -> None:
    async with _client([(403, {"message": "forbidden"})], []) as client:
        read = await prisma.read_assets(TOKEN, {}, limit=10, client=client)
    assert read.error and "Asset Inventory" in read.error and read.rows == []


@pytest.mark.asyncio
async def test_a_failed_login_is_said(monkeypatch: pytest.MonkeyPatch) -> None:
    async def refused(api: str, key: str, secret: str) -> tuple[str | None, str]:
        return None, "401"

    monkeypatch.setattr(provider, "request_prisma_token", refused)
    read = await prisma.read_assets(TOKEN, {}, limit=10, client=object())
    assert read.error == "Prisma Cloud: login failed (401)"


def test_prisma_cloud_accounts_are_offered_as_asset_groups() -> None:
    assert "prisma_cloud" in imp.SECTION_SOURCES["asset_groups"]
    assert imp.SOURCE_FILTERS[("asset_groups", "prisma_cloud")] == ("search",)


def test_an_account_group_row() -> None:
    row = AssetGroupEntry.model_validate(prisma.account_group_row(RESOURCES[0]))
    assert row.name == "prod-aws (AWS)" and row.source == "prisma_cloud"
    assert row.external_id == "prisma_cloud:account:111122223333"
    assert {"account:111122223333", "cloud:aws"} <= set(row.tags)
    assert prisma.account_group_row(RESOURCES[2])["name"] == "p1 (GCP)"
    assert prisma.account_group_row(RESOURCES[3]) == {}


@pytest.mark.asyncio
async def test_read_groups_answers_each_account_with_its_resources(logged_in: list[tuple[str, str, str]]) -> None:
    async with _client([(200, {"resources": RESOURCES})], []) as client:
        read = await prisma.read_groups(TOKEN, {}, limit=10, client=client)
    assert read.error is None and read.total == 3 and not read.truncated
    assert [g["name"] for g in read.rows] == ["corp-azure (Azure)", "p1 (GCP)", "prod-aws (AWS)"]
    assert read.members["prisma_cloud:account:111122223333"] == [RESOURCES[0]["rrn"]]
    assert read.members["prisma_cloud:account:p1"] == ["p1:projects/p1/zones/z/instances/9"]
    for row in read.rows:
        AssetGroupEntry.model_validate(row)


@pytest.mark.asyncio
async def test_read_groups_search_and_refusal(logged_in: list[tuple[str, str, str]]) -> None:
    async with _client([(200, {"resources": RESOURCES})], []) as client:
        read = await prisma.read_groups(TOKEN, {"search": "azure"}, limit=10, client=client)
    assert [g["external_id"] for g in read.rows] == ["prisma_cloud:account:0000-1111"]
    async with _client([(403, {"message": "forbidden"})], []) as client:
        refused = await prisma.read_groups(TOKEN, {}, limit=10, client=client)
    assert refused.error and refused.rows == [] and refused.members == {}


@pytest.mark.asyncio
async def test_no_credential_is_said() -> None:
    read = await prisma.read_assets("https://api.prismacloud.io||ak-id||", {}, limit=10)
    assert read.error == prisma.no_token_message()
