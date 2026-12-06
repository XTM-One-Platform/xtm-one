# SPDX-License-Identifier: Apache-2.0

"""runZero as an inventory source (#3929): mapping and reads on recorded export rows."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import httpx
import pytest

from app.services import organization_context_groups as groups_mod
from app.services import organization_context_import as imp
from app.services import organization_context_runzero as runzero
from app.services.organization_asset_identity import BUILTIN_SOURCE_CLASSES
from app.services.organization_asset_store import ENDPOINT_SOFTWARE_FORMATS
from app.services.organization_context import AssetEntry, AssetGroupEntry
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
        "site_id": "s-1",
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
    {
        "id": "a-3",
        "names": ["plc-7"],
        "type": "Something new",
        "last_seen": NOW,
        "site_id": "s-1",
        "site_name": "Paris",
    },
    {"names": ["no-id"]},
]

SOFTWARE: list[dict[str, Any]] = [
    {
        "software_asset_id": "a-1",
        "software_vendor": "OpenSSH",
        "software_product": "OpenSSH",
        "software_version": "8.9p1",
        "software_cpe23": "cpe:2.3:a:openbsd:openssh:8.9p1:*:*:*:*:*:*:*",
    },
    {
        "software_asset_id": "a-1",
        "software_vendor": "OpenSSH",
        "software_product": "OpenSSH",
        "software_version": "8.9p1",
    },
    {"software_asset_id": "a-1", "software_product": "nginx"},
    {"software_asset_id": "not-read", "software_product": "Apache"},
    {"software_asset_id": "a-2", "software_product": ""},
]


def test_runzero_is_registered_on_the_inventory() -> None:
    assert "runzero" in imp.SECTION_SOURCES["assets"]
    assert "runzero" in imp.SECTION_SOURCES["asset_groups"]
    assert imp.SOURCE_FILTERS[("assets", "runzero")] == runzero.FILTERS
    assert imp.SOURCE_FILTERS[("asset_groups", "runzero")] == ("search",)
    assert "runzero" in ENDPOINT_SOFTWARE_FORMATS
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


def _client(
    status: int, body: Any, seen: list[httpx.Request], software: tuple[int, Any] = (200, [])
) -> httpx.AsyncClient:
    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.path.endswith("/software.json"):
            return httpx.Response(software[0], json=software[1])
        return httpx.Response(status, json=body)

    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def test_software_per_asset_dedupes_and_keeps_the_read_assets() -> None:
    found = runzero.software_by_asset(SOFTWARE, {"a-1", "a-2"})
    assert set(found) == {"a-1"}
    assert found["a-1"][0] == {
        "vendor": "OpenSSH",
        "product": "OpenSSH",
        "version": "8.9p1",
        "cpe": "cpe:2.3:a:openbsd:openssh:8.9p1:*:*:*:*:*:*:*",
    }
    assert found["a-1"][1] == {"vendor": "", "product": "nginx", "version": "unknown"}


def test_a_site_group_row() -> None:
    row = AssetGroupEntry.model_validate(runzero.site_group_row(ASSETS[0]))
    assert row.name == "Paris" and row.source == "runzero" and row.external_id == "runzero:site:s-1"
    assert runzero.site_group_row(ASSETS[1]) == {}


@pytest.mark.asyncio
async def test_read_assets_reads_the_software(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(runzero, "last_seen_cutoff", lambda filters, now=None: 0)
    seen: list[httpx.Request] = []
    async with _client(200, ASSETS, seen, (200, SOFTWARE)) as client:
        read = await runzero.read_assets(TOKEN, {}, limit=100, client=client)
    assert [r.url.path for r in seen][-1].endswith("/export/org/software.json")
    assert read.software_rows == 2 and set(read.software) == {"a-1"} and not read.software_unread


@pytest.mark.asyncio
async def test_skip_software_and_a_refused_software_read(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(runzero, "last_seen_cutoff", lambda filters, now=None: 0)
    seen: list[httpx.Request] = []
    async with _client(200, ASSETS, seen, (200, SOFTWARE)) as client:
        skipped = await runzero.read_assets(TOKEN, {"skip_software": "true"}, limit=100, client=client)
    assert len(seen) == 1 and skipped.software == {}
    async with _client(200, ASSETS, [], (403, {"error": "forbidden"})) as client:
        read = await runzero.read_assets(TOKEN, {}, limit=100, client=client)
    # The assets still sync; their stored software is kept, never read as none.
    assert read.error is None and len(read.rows) == 3
    assert read.software_unread == {"a-1", "a-2", "a-3"} and "Organization API token" in read.software_error


@pytest.mark.asyncio
async def test_read_groups_answers_each_site_with_its_assets() -> None:
    seen: list[httpx.Request] = []
    async with _client(200, ASSETS, seen) as client:
        read = await runzero.read_groups(TOKEN, {}, limit=10, client=client)
    assert len(seen) == 1  # no software read for groups
    assert read.error is None and read.total == 1
    assert read.rows[0]["external_id"] == "runzero:site:s-1"
    assert read.members == {"runzero:site:s-1": ["a-1", "a-3"]}
    async with _client(200, ASSETS, []) as client:
        none = await runzero.read_groups(TOKEN, {"search": "berlin"}, limit=10, client=client)
    assert none.rows == [] and none.total == 0
    async with _client(403, {"error": "forbidden"}, []) as client:
        refused = await runzero.read_groups(TOKEN, {}, limit=10, client=client)
    assert refused.error and refused.rows == [] and refused.members == {}


@pytest.mark.asyncio
async def test_read_groups_routes_runzero(monkeypatch: pytest.MonkeyPatch) -> None:
    async def no_credential(db: Any, user_id: str) -> tuple[None, str]:
        return None, "no runZero integration is connected"

    monkeypatch.setattr(runzero, "credential", no_credential)
    read = await groups_mod.read_groups(None, "u", "runzero", {}, limit=10)
    assert read.error == "runzero: no runZero integration is connected"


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
