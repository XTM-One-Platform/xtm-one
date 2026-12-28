# SPDX-License-Identifier: Apache-2.0

"""Wiz as an inventory source (#3925, slice 2): mapping and reads on recorded GraphQL fixtures."""

from __future__ import annotations

from typing import Any

import httpx
import pytest

from app.integrations.providers.wiz import client as wiz_client
from app.services.inventory import platform_import as imp
from app.services.inventory.asset_identity import BUILTIN_SOURCE_CLASSES
from app.services.inventory.asset_store import ENDPOINT_SOFTWARE_FORMATS
from app.services.inventory.connectors import wiz
from app.services.inventory.sources import DISPLAY_NAMES
from app.services.organization.profile import AssetEntry, AssetGroupEntry

TOKEN = "https://api.us1.app.wiz.io||client-id||client-secret"

VM = {
    "id": "a1b2c3d4-0000-4000-8000-000000000001",
    "name": "web-01",
    "type": "VIRTUAL_MACHINE",
    "properties": {
        "providerUniqueId": "arn:aws:ec2:eu-west-1:123456789012:instance/i-0abc",
        "cloudPlatform": "AWS",
        "region": "eu-west-1",
        "subscriptionExternalId": "123456789012",
        "hostname": "web-01.prod.example.com",
        "operatingSystem": "Linux",
        "isAccessibleFromInternet": True,
        "environments": ["Production"],
        "tags": {"team": "payments", "pci": ""},
        "updatedAt": "2026-12-04T10:00:00Z",
    },
    "technologies": [
        {"id": "t1", "name": "nginx", "version": "1.24.0"},
        {"id": "t2", "name": "OpenSSL"},
        {"id": "t3", "name": "nginx", "version": "1.24.0"},
    ],
}
BUCKET = {
    "id": "b1",
    "name": "logs-bucket",
    "type": "BUCKET",
    "properties": {"cloudPlatform": "GCP", "isPublic": False},
}


def _resp(body: Any, status: int = 200, headers: dict[str, str] | None = None) -> httpx.Response:
    """A recorded answer, a real response so the shared retry reads it as the API's."""
    request = httpx.Request("POST", "https://api.us1.app.wiz.io/graphql")
    return httpx.Response(status, json=body, headers=headers, request=request)


class _Client:
    """Answers recorded GraphQL bodies in order and keeps every request."""

    def __init__(self, *answers: httpx.Response) -> None:
        self.answers = list(answers)
        self.calls: list[dict[str, Any]] = []

    async def request(self, method: str, url: str, **kwargs: Any) -> httpx.Response:
        self.calls.append({"method": method, "url": url, **kwargs})
        return self.answers.pop(0)


@pytest.fixture(autouse=True)
def _bearer(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _token(self: Any) -> str:
        return "bearer"

    monkeypatch.setattr(wiz_client._Graph, "_bearer", _token)


def _graph(*entities: dict[str, Any], total: int | None = None, next_cursor: str = "") -> httpx.Response:
    return _resp(
        {
            "data": {
                "graphSearch": {
                    "totalCount": total if total is not None else len(entities),
                    "pageInfo": {"hasNextPage": bool(next_cursor), "endCursor": next_cursor or None},
                    "nodes": [{"entities": [e]} for e in entities],
                }
            }
        }
    )


def test_wiz_is_registered_on_the_inventory() -> None:
    assert "wiz" in imp.SECTION_SOURCES["assets"]
    assert "wiz" in imp.SECTION_SOURCES["asset_groups"]
    assert imp.SOURCE_FILTERS[("assets", "wiz")] == wiz.FILTERS
    assert imp.SOURCE_FILTERS[("asset_groups", "wiz")] == wiz.GROUP_FILTERS
    assert DISPLAY_NAMES["wiz"] == "Wiz"
    assert BUILTIN_SOURCE_CLASSES["wiz"] == "cspm"
    assert "wiz" in ENDPOINT_SOFTWARE_FORMATS


def test_vm_maps_to_a_host_with_identity_keys() -> None:
    row = wiz.asset_row(VM)
    entry = AssetEntry.model_validate(row)
    assert (entry.category, entry.subcategory) == ("host", "virtual_machine")
    assert entry.cloud_resource_id == "arn:aws:ec2:eu-west-1:123456789012:instance/i-0abc"
    assert (entry.hostname, entry.fqdn) == ("web-01", "web-01.prod.example.com")
    assert entry.os_family == "Linux"
    assert entry.internet_facing == "yes"
    assert entry.environment == "production"
    assert entry.source == "wiz" and entry.external_id == VM["id"]
    assert {
        "wiz:virtual_machine",
        "cloud:aws",
        "region:eu-west-1",
        "account:123456789012",
        "team:payments",
        "pci",
    } <= set(entry.tags)
    assert entry.last_seen == "2026-12-04T10:00:00Z"


def test_bucket_without_native_id_keys_on_the_graph_id() -> None:
    row = wiz.asset_row(BUCKET)
    assert (row["category"], row["subcategory"]) == ("cloud_resource", "storage")
    assert row["cloud_resource_id"] == "wiz:b1"
    assert row["internet_facing"] == "no"
    assert "hostname" not in row
    assert wiz.asset_row({"name": "no id"}) == {}


def test_unknown_type_is_a_cloud_resource_other() -> None:
    row = wiz.asset_row({"id": "x", "type": "SOMETHING_NEW", "properties": {}})
    assert (row["category"], row["subcategory"]) == ("cloud_resource", "cloud_other")
    assert row["internet_facing"] == "unknown"


def test_technologies_deduplicate_and_default_the_version() -> None:
    assert wiz.technologies(VM) == [
        {"vendor": "", "product": "nginx", "version": "1.24.0"},
        {"vendor": "", "product": "OpenSSL", "version": "unknown"},
    ]


def test_query_input_reads_the_filters() -> None:
    query = wiz.assets_query_input(
        {"entity_type": ["virtual_machine", "NOT_A_TYPE"], "cloud_platform": "AWS", "subscription": ["1", "2"]}
    )
    assert query["type"] == ["VIRTUAL_MACHINE"]
    assert query["where"] == {"cloudPlatform": {"EQUALS": ["AWS"]}, "subscriptionExternalId": {"EQUALS": ["1", "2"]}}
    assert wiz.assets_query_input({})["type"] == list(wiz.ENTITY_TAXONOMY)
    assert wiz.project_id({"project": "p-1"}) == "p-1" and wiz.project_id({}) == "*"


@pytest.mark.asyncio
async def test_read_assets_pages_and_keeps_software() -> None:
    client = _Client(_graph(VM, total=2, next_cursor="c1"), _graph(BUCKET, total=2))
    read = await wiz.read_assets(TOKEN, {}, limit=100, client=client)
    assert read.error is None
    assert [r["external_id"] for r in read.rows] == [VM["id"], "b1"]
    assert read.total == 2 and not read.truncated
    assert len(read.software[VM["id"]]) == 2 and read.software["b1"] == []
    assert client.calls[0]["url"] == "https://api.us1.app.wiz.io/graphql"
    assert client.calls[0]["json"]["variables"]["tech"] is True
    assert client.calls[1]["json"]["variables"]["after"] == "c1"


@pytest.mark.asyncio
async def test_read_assets_skip_software_and_limit() -> None:
    client = _Client(_graph(VM, total=5, next_cursor="c1"))
    read = await wiz.read_assets(TOKEN, {"skip_software": "true"}, limit=1, client=client)
    assert len(read.rows) == 1 and read.software == {}
    assert read.truncated
    assert client.calls[0]["json"]["variables"]["tech"] is False
    assert client.calls[0]["json"]["variables"]["first"] == 1


@pytest.mark.asyncio
async def test_a_rate_limited_query_is_retried(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _no_sleep(seconds: float) -> None:
        return None

    monkeypatch.setattr("app.integrations.http.asyncio.sleep", _no_sleep)
    client = _Client(_resp({}, 429, {"Retry-After": "0"}), _graph(BUCKET))
    read = await wiz.read_assets(TOKEN, {}, limit=10, client=client)
    assert read.error is None
    assert [r["external_id"] for r in read.rows] == ["b1"]
    assert len(client.calls) == 2 and client.calls[0]["method"] == "POST"


@pytest.mark.asyncio
async def test_a_refusal_names_the_scopes() -> None:
    read = await wiz.read_assets(TOKEN, {}, limit=10, client=_Client(_resp({}, 403)))
    assert read.error and "read:resources" in read.error
    denied = _resp({"errors": [{"message": "Unauthorized: missing permission"}]})
    read = await wiz.read_assets(TOKEN, {}, limit=10, client=_Client(denied))
    assert read.error and "read:projects" in read.error


@pytest.mark.asyncio
async def test_an_unconfigured_token_reads_nothing() -> None:
    client = _Client()
    read = await wiz.read_assets("||client-id||", {}, limit=10, client=client)
    assert read.error == wiz.no_token_message() and client.calls == []


def test_project_rows_leave_folders_and_archived_out() -> None:
    row = wiz.group_row({"id": "p1", "name": "Payments", "slug": "payments", "description": "PCI scope"})
    assert AssetGroupEntry.model_validate(row).name == "Payments"
    assert row["tags"] == ["wiz:project:payments"]
    assert wiz.group_row({"id": "p2", "name": "Folder", "isFolder": True}) == {}
    assert wiz.group_row({"id": "p3", "name": "Old", "archived": True}) == {}


@pytest.mark.asyncio
async def test_read_groups_with_members() -> None:
    projects = _resp(
        {
            "data": {
                "projects": {
                    "totalCount": 2,
                    "pageInfo": {"hasNextPage": False, "endCursor": None},
                    "nodes": [
                        {"id": "p1", "name": "Payments", "slug": "payments"},
                        {"id": "p2", "name": "Data lake", "slug": "data"},
                    ],
                }
            }
        }
    )
    members = _graph({"id": VM["id"]}, {"id": "b1"})
    client = _Client(projects, members)
    read = await wiz.read_groups(TOKEN, {"search": "pay"}, limit=10, client=client)
    assert read.error is None
    assert [r["external_id"] for r in read.rows] == ["p1"]
    assert read.members == {"p1": [VM["id"], "b1"]}
    assert client.calls[1]["json"]["variables"]["projectId"] == "p1"


@pytest.mark.asyncio
async def test_a_failed_member_read_keeps_the_stored_members() -> None:
    projects = _resp(
        {
            "data": {
                "projects": {
                    "pageInfo": {"hasNextPage": False},
                    "nodes": [{"id": "p1", "name": "Payments"}],
                }
            }
        }
    )
    client = _Client(projects, _resp({}, 500))
    read = await wiz.read_groups(TOKEN, {}, limit=10, client=client)
    assert read.members == {} and read.members_unread == {"p1"}


@pytest.mark.asyncio
async def test_read_source_routes_wiz(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _credential(db: Any, user_id: str) -> tuple[str, str]:
        return TOKEN, ""

    async def _read(token: str, filters: dict[str, Any], *, limit: int, client: Any = None) -> Any:
        read = wiz.EndpointRead(rows=[wiz.asset_row(VM)], software={VM["id"]: wiz.technologies(VM)}, total=1)
        return read

    monkeypatch.setattr(wiz, "credential", _credential)
    monkeypatch.setattr(wiz, "read_assets", _read)
    import uuid

    result = await imp.read_source(None, user_id=uuid.uuid4(), section="assets", source="wiz", filters={})
    assert result.error is None
    assert [r.cloud_resource_id for r in result.rows] == ["arn:aws:ec2:eu-west-1:123456789012:instance/i-0abc"]
    assert result.software_rows == 2


@pytest.mark.asyncio
async def test_the_filter_options_list_the_entity_types() -> None:
    import uuid

    options = await imp.filter_options(None, user_id=uuid.uuid4(), section="assets", source="wiz")
    assert [o["value"] for o in options.options["entity_type"]] == list(wiz.ENTITY_TAXONOMY)
