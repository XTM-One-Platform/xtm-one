# SPDX-License-Identifier: Apache-2.0

"""SentinelOne as an inventory source (#3928 S5): recorded management API answers, no live console."""

from __future__ import annotations

from typing import Any

import pytest

from app.services import organization_context_import as imp
from app.services import organization_context_sentinelone as s1
from app.services.organization_asset_identity import BUILTIN_SOURCE_CLASSES
from app.services.organization_asset_store import ENDPOINT_SOFTWARE_FORMATS
from app.services.organization_context import AssetEntry
from app.services.organization_context_sources import DISPLAY_NAMES

TOKEN = "https://usea1.sentinelone.net||s1-api-token"
AGENTS = [
    {
        "id": "1001",
        "computerName": "WEB-01",
        "domain": "corp.example.com",
        "osName": "Windows Server 2022 Datacenter",
        "osType": "windows",
        "osRevision": "20348",
        "machineType": "server",
        "serialNumber": "SN-WEB-01",
        "lastActiveDate": "2026-12-05T10:00:00Z",
        "lastIpToMgmt": "10.0.0.10",
        "externalIp": "203.0.113.10",
        "networkInterfaces": [{"inet": ["10.0.0.10"], "physical": "00-50-56-AA-BB-CC"}],
        "siteId": "s1",
        "siteName": "Paris",
        "groupId": "g1",
        "groupName": "Servers",
        "isActive": True,
    },
    {
        "id": "1002",
        "computerName": "mac-01.corp.example.com",
        "osName": "macOS Sonoma",
        "osType": "macos",
        "osRevision": "14.5",
        "machineType": "laptop",
        "lastActiveDate": "2026-12-01T08:00:00Z",
        "networkInterfaces": [{"inet": ["10.0.1.20"], "physical": "aa:bb:cc:dd:ee:ff"}],
        "siteId": "s1",
        "groupId": "g2",
        "isActive": False,
    },
    {"computerName": "no-id"},
]
APPS = [
    {"agentId": "1001", "name": "OpenSSL", "version": "3.0.13", "publisher": "OpenSSL Project"},
    {"agentId": "1001", "name": "OpenSSL", "version": "3.0.13", "publisher": "OpenSSL Project"},
    {"agentId": "1001", "name": "Notepad++", "publisher": "Don Ho"},
    {"agentId": "1002", "name": "Google Chrome", "version": "131.0", "publisher": "Google"},
    {"agentId": "", "name": "orphan"},
]
SITES = [{"id": "s1", "name": "Paris"}, {"id": "s2", "name": "Empty site"}]
GROUPS = [
    {"id": "g1", "name": "Servers", "type": "static", "siteName": "Paris"},
    {"id": "g2", "name": "Laptops", "type": "dynamic", "siteName": "Paris"},
]


class _Resp:
    def __init__(self, status: int, body: Any) -> None:
        self.status_code = status
        self.is_success = 200 <= status < 300
        self._body = body
        self.headers: dict[str, str] = {}
        self.text = ""

    def json(self) -> Any:
        return self._body


class _Http:
    """Answers each path with its recorded pages; records the params it was asked."""

    def __init__(self, routes: dict[str, list[Any]], status: int = 200) -> None:
        self.routes = {k: list(v) for k, v in routes.items()}
        self.status = status
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def request(self, method: str, url: str, **kwargs: Any) -> _Resp:
        path = url.split("/web/api/v2.1", 1)[1]
        self.calls.append((path, dict(kwargs.get("params") or {})))
        if self.status != 200:
            return _Resp(self.status, {})
        pages = self.routes.get(path) or [{"data": []}]
        return _Resp(200, pages.pop(0) if len(pages) > 1 else pages[0])

    async def get(self, url: str, **kwargs: Any) -> _Resp:
        return await self.request("get", url, **kwargs)


def _page(data: Any, cursor: str = "", total: int | None = None) -> dict[str, Any]:
    pagination: dict[str, Any] = {"nextCursor": cursor or None}
    if total is not None:
        pagination["totalItems"] = total
    return {"data": data, "pagination": pagination}


def test_registered_as_an_edr_source_of_assets_and_groups() -> None:
    assert "sentinelone" in imp.SECTION_SOURCES["assets"]
    assert "sentinelone" in imp.SECTION_SOURCES["asset_groups"]
    assert imp.SOURCE_FILTERS[("assets", "sentinelone")] == s1.FILTERS
    assert imp.SOURCE_FILTERS[("asset_groups", "sentinelone")] == ("search",)
    assert BUILTIN_SOURCE_CLASSES["sentinelone"] == "edr"
    assert DISPLAY_NAMES["sentinelone"] == "SentinelOne"
    assert "sentinelone" in ENDPOINT_SOFTWARE_FORMATS


def test_agent_row_fills_the_identity_keys() -> None:
    row = s1.agent_row(AGENTS[0])
    assert row["external_id"] == "1001"
    assert row["source"] == "sentinelone"
    assert row["hostname"] == "WEB-01"
    assert row["fqdn"] == "WEB-01.corp.example.com"
    assert row["serial"] == "SN-WEB-01"
    assert row["mac"] == ["00:50:56:AA:BB:CC"]
    assert row["ip"] == ["10.0.0.10", "203.0.113.10"]
    assert row["category"] == "host"
    assert row["subcategory"] == "server"
    assert row["os_version"] == "20348"
    assert row["last_seen"] == "2026-12-05T10:00:00Z"
    assert "sentinelone:site:Paris" in row["tags"] and "sentinelone:group:Servers" in row["tags"]
    AssetEntry.model_validate(row)


def test_agent_row_splits_an_fqdn_name_and_tags_an_inactive_agent() -> None:
    row = s1.agent_row(AGENTS[1])
    assert row["hostname"] == "mac-01"
    assert row["fqdn"] == "mac-01.corp.example.com"
    assert row["mac"] == ["aa:bb:cc:dd:ee:ff"]
    assert "sentinelone:inactive" in row["tags"]
    AssetEntry.model_validate(row)


def test_software_by_agent_dedupes_and_marks_an_unknown_version() -> None:
    software = s1.software_by_agent(APPS)
    assert set(software) == {"1001", "1002"}
    assert {"vendor": "OpenSSL Project", "product": "OpenSSL", "version": "3.0.13"} in software["1001"]
    assert {"vendor": "Don Ho", "product": "Notepad++", "version": "unknown"} in software["1001"]
    assert len(software["1001"]) == 2


def test_agent_params_map_platforms_and_window() -> None:
    params = s1.agent_params({"platform": ["Windows", "Linux", "Plan9"]}, since_iso="2026-11-05T00:00:00Z")
    assert params == {
        "isDecommissioned": "false",
        "osTypes": "windows,linux",
        "lastActiveDate__gte": "2026-11-05T00:00:00Z",
    }
    assert s1.agent_params({}) == {"isDecommissioned": "false"}


@pytest.mark.asyncio
async def test_read_assets_pages_agents_then_reads_their_applications() -> None:
    http = _Http(
        {
            "/agents": [_page(AGENTS[:1], "c2", total=3), _page(AGENTS[1:])],
            "/installed-applications": [_page(APPS)],
        }
    )
    read = await s1.read_assets(TOKEN, {}, limit=100, client=http)
    assert read.error is None
    assert [r["external_id"] for r in read.rows] == ["1001", "1002"]
    assert read.total == 3
    assert read.software_rows == 3
    agent_calls = [p for path, p in http.calls if path == "/agents"]
    assert agent_calls[1]["cursor"] == "c2"
    app_calls = [p for path, p in http.calls if path == "/installed-applications"]
    assert app_calls == [{"limit": s1.PAGE_SIZE, "agentIds": "1001,1002"}]


@pytest.mark.asyncio
async def test_read_assets_skips_software_when_asked() -> None:
    http = _Http({"/agents": [_page(AGENTS)]})
    read = await s1.read_assets(TOKEN, {"skip_software": True}, limit=100, client=http)
    assert read.software == {}
    assert all(path == "/agents" for path, _ in http.calls)


@pytest.mark.asyncio
async def test_a_refusal_names_the_permission_and_answers_nothing_partial() -> None:
    read = await s1.read_assets(TOKEN, {}, limit=100, client=_Http({}, status=403))
    assert read.rows == []
    assert read.error and "HTTP 403" in read.error and "Viewer" in read.error


@pytest.mark.asyncio
async def test_no_token_is_answered() -> None:
    read = await s1.read_assets("", {}, limit=10, client=_Http({}))
    assert read.error == s1.no_token_message()


@pytest.mark.asyncio
async def test_read_groups_maps_sites_and_groups_with_their_agents() -> None:
    http = _Http(
        {
            "/sites": [{"data": {"allSites": {}, "sites": SITES}, "pagination": {}}],
            "/groups": [_page(GROUPS)],
            "/agents": [_page(AGENTS)],
        }
    )
    read = await s1.read_groups(TOKEN, {}, limit=50, client=http)
    assert read.error is None
    names = [r["name"] for r in read.rows]
    assert names == [
        "SentinelOne site Paris",
        "SentinelOne site Empty site",
        "SentinelOne group Servers",
        "SentinelOne group Laptops",
    ]
    assert read.members["sentinelone:site/s1"] == ["1001", "1002"]
    assert read.members["sentinelone:site/s2"] == []
    assert read.members["sentinelone:group/g1"] == ["1001"]
    assert "sentinelone:dynamic" in read.rows[3]["tags"]


@pytest.mark.asyncio
async def test_read_groups_search_filter() -> None:
    http = _Http({"/sites": [_page(SITES)], "/groups": [_page(GROUPS)], "/agents": [_page(AGENTS)]})
    read = await s1.read_groups(TOKEN, {"search": "laptop"}, limit=50, client=http)
    assert [r["external_id"] for r in read.rows] == ["sentinelone:group/g2"]


def test_filter_options_offer_the_platforms() -> None:
    assert s1.FILTER_VALUES["platform"] == ("Windows", "macOS", "Linux")
