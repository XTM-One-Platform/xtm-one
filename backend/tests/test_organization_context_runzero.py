# SPDX-License-Identifier: Apache-2.0

"""runZero as an inventory source (#3929): mapping and reads on recorded export rows."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import httpx
import pytest

from app.services import organization_context_import as imp
from app.services import organization_context_runzero as runzero
from app.services.organization_asset_identity import BUILTIN_SOURCE_CLASSES
from app.services.organization_context import AssetEntry
from app.services.organization_context_sources import DISPLAY_NAMES

TOKEN = "||rz-token"
NOW = int(datetime(2026, 12, 1, tzinfo=UTC).timestamp())

ASSETS: list[dict[str, Any]] = [
    {
        "id": "a-1",
        "names": ["web-01", "web-01.corp.example"],
        "addresses": ["10.0.0.5", "10.0.0.5"],
        "macs": ["00-1A-2B-3C-4D-5E"],
        "type": "Server",
        "os": "Ubuntu Linux",
        "os_version": "22.04",
        "alive": True,
        "last_seen": NOW - 3600,
        "site_name": "Paris",
        "tags": {"owner": "team-web", "pci": ""},
    },
    {
        "id": "a-2",
        "names": [],
        "addresses": ["10.0.0.9"],
        "type": "Printer",
        "alive": False,
        "last_seen": NOW - 40 * 86400,
    },
    {"id": "a-3", "names": ["plc-7"], "type": "Something new", "last_seen": NOW},
    {"names": ["no-id"]},
]


def test_runzero_is_registered_on_the_inventory() -> None:
    assert "runzero" in imp.SECTION_SOURCES["assets"]
    assert imp.SOURCE_FILTERS[("assets", "runzero")] == runzero.FILTERS
    assert DISPLAY_NAMES["runzero"] == "runZero"
    assert BUILTIN_SOURCE_CLASSES["runzero"] == "cmdb"


def test_every_type_maps_to_the_taxonomy() -> None:
    for category, subcategory in runzero.TYPE_TAXONOMY.values():
        AssetEntry.model_validate({"name": "x", "category": category, "subcategory": subcategory})
    assert runzero.asset_taxonomy("Something new") == ("generic_asset", "")


def test_a_server_maps_with_its_identity_keys() -> None:
    row = AssetEntry.model_validate(runzero.asset_row(ASSETS[0]))
    assert (row.category, row.subcategory) == ("host", "server")
    assert (row.name, row.hostname, row.fqdn) == ("web-01", "web-01", "web-01.corp.example")
    assert row.ip == ["10.0.0.5"] and row.mac == ["00:1a:2b:3c:4d:5e"]
    assert row.os_family == "Linux" and row.os_version == "22.04" and row.status == "active"
    assert row.source == "runzero" and row.external_id == "a-1" and row.last_seen.endswith("Z")
    assert {"runzero_type:server", "site:Paris", "owner:team-web", "pci"} <= set(row.tags)


def test_an_unnamed_offline_device_is_named_by_its_address() -> None:
    row = AssetEntry.model_validate(runzero.asset_row(ASSETS[1]))
    assert row.name == "10.0.0.9" and row.status == "inactive"
    assert (row.category, row.subcategory) == ("iot_ot_device", "printer_peripheral")
    assert runzero.asset_row(ASSETS[3]) == {}


def test_last_seen_window() -> None:
    now = datetime.fromtimestamp(NOW, tz=UTC)
    assert runzero.last_seen_cutoff({}, now=now) == 0
    assert runzero.last_seen_cutoff({"last_seen_days": "30"}, now=now) == NOW - 30 * 86400
    assert runzero.last_seen_cutoff({"last_seen_days": "x"}, now=now) == 0


def _client(status: int, body: Any, seen: list[httpx.Request]) -> httpx.AsyncClient:
    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(status, json=body)

    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


@pytest.mark.asyncio
async def test_read_assets_maps_the_export(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(runzero, "last_seen_cutoff", lambda filters, now=None: 0)
    seen: list[httpx.Request] = []
    async with _client(200, ASSETS, seen) as client:
        read = await runzero.read_assets(TOKEN, {"search": "alive:t"}, limit=100, client=client)
    assert read.error is None and read.total == 3 and not read.truncated
    assert str(seen[0].url).startswith("https://console.runzero.com/api/v1.0/export/org/assets.json")
    assert seen[0].url.params["search"] == "alive:t"
    assert seen[0].headers["Authorization"] == "Bearer rz-token"
    for row in read.rows:
        AssetEntry.model_validate(row)


@pytest.mark.asyncio
async def test_window_and_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(runzero, "last_seen_cutoff", lambda filters, now=None: NOW - 30 * 86400)
    async with _client(200, ASSETS, []) as client:
        read = await runzero.read_assets(TOKEN, {"last_seen_days": "30"}, limit=1, client=client)
    assert read.total == 2 and read.truncated and [r["external_id"] for r in read.rows] == ["a-1"]


@pytest.mark.asyncio
async def test_a_refused_read_fails_so_nothing_is_retired() -> None:
    async with _client(403, {"error": "forbidden"}, []) as client:
        read = await runzero.read_assets(TOKEN, {}, limit=10, client=client)
    assert read.error and "Organization API token" in read.error and read.rows == []


@pytest.mark.asyncio
async def test_no_credential_is_said() -> None:
    read = await runzero.read_assets("https://rz.example||", {}, limit=10)
    assert read.error == runzero.no_token_message()
