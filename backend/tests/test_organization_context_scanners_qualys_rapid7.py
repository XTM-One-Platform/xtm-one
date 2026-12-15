# SPDX-License-Identifier: Apache-2.0

"""Qualys and Rapid7 InsightVM as inventory sources (#3928, slice 2b): mapping and reads on recorded pages.

Recorded fixtures only (the Qualys host list XML and the InsightVM ``/vm/v4/integration/assets`` page
shapes): no live tenant.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest
from app.services.inventory import platform_import as imp
from app.services.inventory.asset_identity import (BUILTIN_SOURCE_CLASSES,
                                                   dedupe_section)
from app.services.inventory.connectors import scanners
from app.services.inventory.sources import DISPLAY_NAMES
from app.services.organization.profile import AssetEntry, AssetGroupEntry

QUALYS_TOKEN = "https://qualysapi.qualys.eu||api-user||secret"
RAPID7_TOKEN = "https://eu.api.insight.rapid7.com||key-1"

QUALYS_PAGE_1 = """<?xml version="1.0" encoding="UTF-8" ?>
<HOST_LIST_OUTPUT><RESPONSE><DATETIME>2026-12-06T03:00:00Z</DATETIME><HOST_LIST>
<HOST><ID>101</ID><IP>10.0.4.12</IP><TRACKING_METHOD>AGENT</TRACKING_METHOD>
<DNS><![CDATA[srv-db-01.corp.acme.io]]></DNS><DNS_DATA><FQDN><![CDATA[srv-db-01.corp.acme.io]]></FQDN></DNS_DATA>
<NETBIOS><![CDATA[SRV-DB-01]]></NETBIOS><OS><![CDATA[Microsoft Windows Server 2022 Standard]]></OS>
<LAST_ACTIVITY>2026-12-05T03:10:00Z</LAST_ACTIVITY>
<TAGS><TAG><TAG_ID>7001</TAG_ID><NAME><![CDATA[Paris]]></NAME></TAG></TAGS></HOST>
<HOST><ID>102</ID><IP>10.0.9.77</IP><TRACKING_METHOD>IP</TRACKING_METHOD>
<OS><![CDATA[Cisco IOS]]></OS><LAST_VULN_SCAN_DATETIME>2026-11-01T00:00:00Z</LAST_VULN_SCAN_DATETIME>
<TAGS><TAG><TAG_ID>7001</TAG_ID><NAME><![CDATA[Paris]]></NAME></TAG></TAGS></HOST>
</HOST_LIST><WARNING><CODE>1980</CODE><TEXT>more</TEXT>
<URL><![CDATA[https://qualysapi.qualys.eu/api/2.0/fo/asset/host/?action=list&id_min=103]]></URL></WARNING>
</RESPONSE></HOST_LIST_OUTPUT>"""

QUALYS_PAGE_2 = """<?xml version="1.0" encoding="UTF-8" ?>
<HOST_LIST_OUTPUT><RESPONSE><HOST_LIST>
<HOST><ID>103</ID><IP>10.1.2.3</IP><TRACKING_METHOD>EC2</TRACKING_METHOD>
<DNS><![CDATA[ip-10-1-2-3]]></DNS><OS><![CDATA[Ubuntu Linux 22.04]]></OS>
<LAST_VM_AUTH_SCANNED_DATE>2026-12-03T10:00:00Z</LAST_VM_AUTH_SCANNED_DATE>
<LAST_VULN_SCAN_DATETIME>2026-12-03T10:00:00Z</LAST_VULN_SCAN_DATETIME>
<CLOUD_RESOURCE_ID>i-0abc</CLOUD_RESOURCE_ID></HOST>
</HOST_LIST></RESPONSE></HOST_LIST_OUTPUT>"""

RAPID7_ASSETS: list[dict[str, Any]] = [
    {
        "id": "site-1-asset-11",
        "host_name": "web-01.corp.acme.io",
        "ip": "10.0.5.20",
        "mac": "00:50:56:A1:B2:C3",
        "os_description": "Ubuntu Linux 22.04",
        "agent_id": "agent-abc",
        "last_assessed_for_vulnerabilities": "2026-12-05T01:00:00Z",
        "tags": [{"name": "Production", "type": "CUSTOM"}, {"name": "Paris", "type": "LOCATION"}],
    },
    {
        "id": "site-1-asset-12",
        "ip": "10.0.5.99",
        "os_name": "Linux",
        "credential_assessments": [{"port": 22, "protocol": "TCP", "status": "SSH login success"}],
        "last_scan_end": "2026-12-04T22:00:00Z",
    },
    {
        "id": "site-1-asset-13",
        "ip": "10.0.5.200",
        "last_scan_end": "2026-10-01T00:00:00Z",
        "tags": [{"name": "Paris", "type": "LOCATION"}],
    },
]


class _Resp:
    def __init__(self, status: int, body: Any = None, text: str = "") -> None:
        self.status_code, self._body, self.text = status, body, text
        self.headers: dict[str, str] = {}
        self.is_success = 200 <= status < 300

    def json(self) -> Any:
        return self._body


class _Client:
    """Answers the recorded responses in order, recording each call."""

    def __init__(self, answers: list[_Resp]) -> None:
        self.answers = list(answers)
        self.calls: list[tuple[str, str, Any]] = []

    async def request(self, method: str, url: str, **kw: Any) -> _Resp:
        self.calls.append((method, url, kw.get("params")))
        return self.answers.pop(0) if self.answers else _Resp(404, {})


def _rapid7_pages() -> _Client:
    return _Client(
        [
            _Resp(200, {"data": RAPID7_ASSETS[:2], "metadata": {"cursor": "c-2"}}),
            _Resp(200, {"data": RAPID7_ASSETS[2:], "metadata": {}}),
        ]
    )


def test_qualys_and_rapid7_are_registered_on_the_inventory() -> None:
    for source in ("qualys", "rapid7"):
        assert source in imp.SECTION_SOURCES["assets"] and source in imp.SECTION_SOURCES["asset_groups"]
        assert imp.SOURCE_FILTERS[("assets", source)] == scanners.FILTERS[source]
        assert imp.SOURCE_FILTERS[("asset_groups", source)] == scanners.GROUP_FILTERS
        assert BUILTIN_SOURCE_CLASSES[source] == "vm"
        assert set(scanners.FILTER_VALUES[source]) <= set(scanners.FILTERS[source])
        assert "skip_software" not in scanners.FILTERS[source]
    assert DISPLAY_NAMES["qualys"] == "Qualys" and DISPLAY_NAMES["rapid7"] == "Rapid7 InsightVM"


def test_a_qualys_page_parses_its_hosts_and_next_id_min() -> None:
    hosts, id_min, error = scanners.qualys_page(QUALYS_PAGE_1)
    assert error == "" and id_min == "103" and [h["id"] for h in hosts] == ["101", "102"]
    assert hosts[0]["tags"] == [("7001", "Paris")]
    assert scanners.qualys_page("<not xml")[2]
    assert (
        scanners.qualys_page("<SIMPLE_RETURN><RESPONSE><CODE>1965</CODE></RESPONSE></SIMPLE_RETURN>")[2]
        == "Qualys: API error 1965"
    )


def test_qualys_hosts_map_with_coverage_and_identity_keys() -> None:
    hosts, _, _ = scanners.qualys_page(QUALYS_PAGE_1)
    agent = AssetEntry.model_validate(scanners.qualys_row(hosts[0]))
    assert (agent.hostname, agent.fqdn) == ("srv-db-01", "srv-db-01.corp.acme.io")
    assert agent.category == "host" and agent.os_family == "Windows" and agent.ip == ["10.0.4.12"]
    assert "qualys:agent" in agent.tags and "scanner:no_agent" not in agent.tags and "tag:Paris" in agent.tags
    rogue = AssetEntry.model_validate(scanners.qualys_row(hosts[1]))
    assert {"qualys:unauthenticated", "scanner:no_agent"} <= set(rogue.tags)
    assert rogue.name == "10.0.9.77" and rogue.external_id == "102"
    [cloud], _, _ = scanners.qualys_page(QUALYS_PAGE_2)
    assert {"qualys:authenticated", "scanner:no_agent"} <= set(scanners.qualys_row(cloud)["tags"])
    assert scanners.qualys_row({"id": ""}) == {}


def test_rapid7_assets_map_with_coverage_and_identity_keys() -> None:
    agent = AssetEntry.model_validate(scanners.rapid7_row(RAPID7_ASSETS[0]))
    assert (agent.hostname, agent.fqdn, agent.mac) == ("web-01", "web-01.corp.acme.io", ["00:50:56:a1:b2:c3"])
    assert agent.source == "rapid7" and "rapid7:agent" in agent.tags and "tag:Production" in agent.tags
    creds = AssetEntry.model_validate(scanners.rapid7_row(RAPID7_ASSETS[1]))
    assert {"rapid7:authenticated", "scanner:no_agent"} <= set(creds.tags) and creds.os_family == "Linux"
    rogue = AssetEntry.model_validate(scanners.rapid7_row(RAPID7_ASSETS[2]))
    assert {"rapid7:unauthenticated", "scanner:no_agent"} <= set(rogue.tags) and rogue.name == "10.0.5.200"
    assert scanners.rapid7_row({}) == {}


def test_a_host_seen_by_qualys_rapid7_and_an_edr_is_one_asset() -> None:
    hosts, _, _ = scanners.qualys_page(QUALYS_PAGE_1)
    edr_row = {
        "name": "srv-db-01",
        "category": "host",
        "source": "crowdstrike",
        "external_id": "aid-1",
        "hostname": "srv-db-01",
        "fqdn": "srv-db-01.corp.acme.io",
    }
    r7 = {**RAPID7_ASSETS[0], "host_name": "srv-db-01.corp.acme.io", "mac": None}
    [canonical] = dedupe_section("assets", [scanners.qualys_row(hosts[0]), scanners.rapid7_row(r7), edr_row])
    assert canonical.sources == ["crowdstrike", "qualys", "rapid7"]


def test_row_filters_read_coverage_and_last_seen() -> None:
    now = datetime(2026, 12, 6, tzinfo=UTC)
    rows = [scanners.rapid7_row(a) for a in RAPID7_ASSETS]
    assert [scanners.row_matches(r, {"scan_coverage": ["unauthenticated"]}, now=now) for r in rows] == [
        False,
        False,
        True,
    ]
    assert [scanners.row_matches(r, {"last_seen_days": "30"}, now=now) for r in rows] == [True, True, False]
    assert scanners.row_matches({"source": "rapid7", "tags": [], "last_seen": ""}, {"last_seen_days": "7"}) is False


@pytest.mark.asyncio
async def test_read_qualys_assets_follows_every_page() -> None:
    client = _Client([_Resp(200, text=QUALYS_PAGE_1), _Resp(200, text=QUALYS_PAGE_2)])
    read = await scanners.read_assets(QUALYS_TOKEN, {}, limit=2, client=client, source="qualys")
    assert read.error is None and read.total == 3 and read.truncated
    assert [r["external_id"] for r in read.rows] == ["101", "102"]
    assert client.calls[0][1].endswith("/api/2.0/fo/asset/host/") and client.calls[1][2]["id_min"] == "103"
    assert client.calls[0][2]["details"] == "All" and client.calls[0][2]["show_tags"] == "1"


@pytest.mark.asyncio
async def test_a_failed_qualys_page_reads_nothing_so_nothing_is_retired() -> None:
    client = _Client([_Resp(200, text=QUALYS_PAGE_1), _Resp(200, text="<broken")])
    read = await scanners.read_assets(QUALYS_TOKEN, {}, limit=10, client=client, source="qualys")
    assert read.error and read.rows == []


@pytest.mark.asyncio
async def test_a_refused_read_names_the_permission() -> None:
    read = await scanners.read_assets(RAPID7_TOKEN, {}, limit=10, client=_Client([_Resp(401, {})]), source="rapid7")
    assert read.error and "InsightVM" in read.error and read.rows == []
    no_key = await scanners.read_assets("https://eu.api.insight.rapid7.com||", {}, limit=10, source="rapid7")
    assert no_key.error == scanners.no_token_message("rapid7")


@pytest.mark.asyncio
async def test_read_rapid7_assets_follows_the_cursor_and_filters() -> None:
    client = _rapid7_pages()
    read = await scanners.read_assets(
        RAPID7_TOKEN, {"scan_coverage": ["agent", "authenticated"]}, limit=10, client=client, source="rapid7"
    )
    assert read.error is None and [r["external_id"] for r in read.rows] == ["site-1-asset-11", "site-1-asset-12"]
    assert client.calls[0][0] == "POST" and "/vm/v4/integration/assets" in client.calls[0][1]
    assert client.calls[1][2]["cursor"] == "c-2"


@pytest.mark.asyncio
async def test_a_rapid7_page_without_data_reads_nothing() -> None:
    client = _Client([_Resp(200, {"data": RAPID7_ASSETS[:1], "metadata": {"cursor": "c-2"}}), _Resp(200, {"oops": 1})])
    read = await scanners.read_assets(RAPID7_TOKEN, {}, limit=10, client=client, source="rapid7")
    assert read.error == "Rapid7: asset page unreadable" and read.rows == []


@pytest.mark.asyncio
async def test_scanner_tags_are_groups_holding_their_assets() -> None:
    read = await scanners.read_groups(RAPID7_TOKEN, {}, limit=10, client=_rapid7_pages(), source="rapid7")
    assert read.error is None
    names = [AssetGroupEntry.model_validate(r).name for r in read.rows]
    assert names == ["Rapid7 tag Paris", "Rapid7 tag Production"]
    assert read.members["rapid7:tag:location:Paris"] == ["site-1-asset-11", "site-1-asset-13"]
    client = _Client([_Resp(200, text=QUALYS_PAGE_1), _Resp(200, text=QUALYS_PAGE_2)])
    qualys = await scanners.read_groups(QUALYS_TOKEN, {"search": "par"}, limit=10, client=client, source="qualys")
    assert [r["external_id"] for r in qualys.rows] == ["qualys:tag:7001"]
    assert qualys.members["qualys:tag:7001"] == ["101", "102"]
