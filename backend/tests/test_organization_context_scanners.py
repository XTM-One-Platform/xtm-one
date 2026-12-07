# SPDX-License-Identifier: Apache-2.0

"""Tenable as an inventory source (#3928, slice 2a): mapping and reads on recorded asset export chunks.

Recorded fixtures only (the Tenable ``/assets/export`` chunk shape): no live tenant.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest

from app.services import organization_context_aws as aws
from app.services import organization_context_import as imp
from app.services import organization_context_scanners as scanners
from app.services.organization_asset_identity import BUILTIN_SOURCE_CLASSES, dedupe_section
from app.services.organization_asset_store import ENDPOINT_SOFTWARE_FORMATS
from app.services.organization_context import AssetEntry, AssetGroupEntry
from app.services.organization_context_sources import DISPLAY_NAMES

TOKEN = "https://cloud.tenable.com||ak||sk"
AGENT_HOST = "5b4f2a10-1c2d-4e5f-8a9b-0c1d2e3f4a5b"
ROGUE = "9e8d7c6b-5a49-4382-a1b0-c9d8e7f6a5b4"
CLOUD = "0f1e2d3c-4b5a-4968-8776-655443322110"

ASSETS: list[dict[str, Any]] = [
    {
        "id": AGENT_HOST,
        "has_agent": True,
        "agent_uuid": "a1",
        "fqdns": ["srv-db-01.corp.acme.io"],
        "hostnames": ["srv-db-01"],
        "ipv4s": ["10.0.4.12"],
        "mac_addresses": ["00-50-56-A1-B2-C3"],
        "operating_systems": ["Microsoft Windows Server 2022 Standard"],
        "system_types": ["general-purpose"],
        "serial_number": "VMware-56 4d",
        "last_seen": "2026-12-05T03:10:00.000Z",
        "installed_software": [
            "cpe:/a:openssl:openssl:3.0.7",
            "cpe:2.3:a:microsoft:sql_server:2019:*:*:*:*:*:*:*",
            "cpe:/a:openssl:openssl:3.0.7",
            "not-a-cpe",
        ],
        "tags": [{"uuid": "t-1", "key": "Location", "value": "Paris"}],
    },
    {
        "id": ROGUE,
        "has_agent": False,
        "ipv4s": ["10.0.9.77"],
        "mac_addresses": ["005056aabbcc"],
        "operating_systems": [],
        "system_types": ["router"],
        "last_seen": "2026-12-04T22:00:00.000Z",
        "tags": [{"uuid": "t-1", "key": "Location", "value": "Paris"}, {"key": "Owner", "value": "Network"}],
    },
    {
        "id": CLOUD,
        "has_agent": False,
        "last_authenticated_scan_date": "2026-12-03T10:00:00.000Z",
        "hostnames": ["ip-10-1-2-3"],
        "ipv4s": ["10.1.2.3"],
        "operating_systems": ["Linux Kernel 5.15 on Ubuntu 22.04"],
        "aws_ec2_instance_id": "i-0abc",
        "aws_region": "eu-west-1",
        "aws_owner_id": "123456789012",
        "last_seen": "2026-12-05T01:00:00.000Z",
    },
]


class _Resp:
    def __init__(self, status: int, body: Any) -> None:
        self.status_code, self._body = status, body
        self.headers: dict[str, str] = {}
        self.text = ""
        self.is_success = 200 <= status < 300

    def json(self) -> Any:
        return self._body


class _Client:
    """Answers the first recorded (verb, path part) that matches, longest parts listed first."""

    def __init__(self, answers: list[tuple[str, str, _Resp]]) -> None:
        self.answers = answers
        self.calls: list[tuple[str, str, Any]] = []

    async def request(self, method: str, url: str, **kw: Any) -> _Resp:
        self.calls.append((method, url, kw.get("json")))
        for verb, part, resp in self.answers:
            if verb == method and part in url:
                return resp
        return _Resp(404, {})


async def _no_sleep(_s: float) -> None:
    return None


def _export(chunks: dict[int, list[dict[str, Any]]], status: str = "FINISHED", **extra: list[int]) -> _Client:
    answers: list[tuple[str, str, _Resp]] = [("GET", f"/chunks/{n}", _Resp(200, body)) for n, body in chunks.items()]
    answers += [
        ("GET", "/status", _Resp(200, {"status": status, "chunks_available": list(chunks), **extra})),
        ("POST", "/assets/export", _Resp(200, {"export_uuid": "x-1"})),
    ]
    return _Client(answers)


def test_tenable_is_registered_on_the_inventory() -> None:
    assert "tenable" in imp.SECTION_SOURCES["assets"]
    assert "tenable" in imp.SECTION_SOURCES["asset_groups"]
    assert imp.SOURCE_FILTERS[("assets", "tenable")] == scanners.FILTERS["tenable"]
    assert imp.SOURCE_FILTERS[("asset_groups", "tenable")] == scanners.GROUP_FILTERS
    assert DISPLAY_NAMES["tenable"] == "Tenable"
    assert BUILTIN_SOURCE_CLASSES["tenable"] == "vm"
    assert "tenable" in ENDPOINT_SOFTWARE_FORMATS
    assert set(scanners.FILTER_VALUES["tenable"]) <= set(scanners.FILTERS["tenable"])


def test_an_agent_host_maps_with_its_identity_keys() -> None:
    row = AssetEntry.model_validate(scanners.asset_row(ASSETS[0]))
    assert (row.category, row.subcategory) == ("host", "server")
    assert (row.hostname, row.fqdn) == ("srv-db-01", "srv-db-01.corp.acme.io")
    assert row.mac == ["00:50:56:a1:b2:c3"] and row.ip == ["10.0.4.12"]
    assert row.os_family == "Windows" and row.serial == "VMware-56 4d"
    assert row.external_id == AGENT_HOST and row.source == "tenable"
    assert "tenable:agent" in row.tags and "scanner:no_agent" not in row.tags
    assert "tag:Location: Paris" in row.tags


def test_an_asset_without_an_agent_is_flagged_for_the_unmanaged_review() -> None:
    rogue = AssetEntry.model_validate(scanners.asset_row(ASSETS[1]))
    assert (rogue.category, rogue.subcategory) == ("network_device", "router")
    assert {"tenable:unauthenticated", "scanner:no_agent"} <= set(rogue.tags)
    assert rogue.name == "10.0.9.77" and rogue.mac == ["00:50:56:aa:bb:cc"]
    cloud = AssetEntry.model_validate(scanners.asset_row(ASSETS[2]))
    assert {"tenable:authenticated", "scanner:no_agent"} <= set(cloud.tags)
    assert scanners.asset_row({"id": ""}) == {}


def test_an_ec2_instance_seen_by_tenable_and_aws_is_one_asset() -> None:
    tenable_row = scanners.asset_row(ASSETS[2])
    assert tenable_row["cloud_resource_id"] == "arn:aws:ec2:eu-west-1:123456789012:instance/i-0abc"
    aws_row = aws.instance_row(
        {"instanceId": "i-0abc", "ownerId": "123456789012", "tags": {"Name": "api"}},
        region="eu-west-1",
        account="123456789012",
    )
    [canonical] = dedupe_section("assets", [tenable_row, aws_row])
    assert canonical.sources == ["aws", "tenable"]


def test_a_host_seen_by_tenable_and_an_edr_on_its_mac_is_one_asset() -> None:
    edr_row = {
        "name": "srv-db-01",
        "category": "host",
        "source": "crowdstrike",
        "external_id": "aid-1",
        "hostname": "srv-db-01",
        "mac": ["00:50:56:a1:b2:c3"],
    }
    [canonical] = dedupe_section("assets", [scanners.asset_row(ASSETS[0]), edr_row])
    assert canonical.sources == ["crowdstrike", "tenable"]


def test_installed_software_reads_its_cpes() -> None:
    assert scanners.asset_software(ASSETS[0]) == [
        {"vendor": "openssl", "product": "openssl", "version": "3.0.7"},
        {"vendor": "microsoft", "product": "sql server", "version": "2019"},
    ]
    assert scanners.software_of("cpe:/a:acme:tool") == {"vendor": "acme", "product": "tool", "version": "unknown"}
    assert scanners.software_of("cpe:/h:cisco:router:1") is None


def test_the_export_body_filters_on_last_seen() -> None:
    now = datetime(2026, 12, 6, tzinfo=UTC)
    assert scanners.export_body({}) == {"chunk_size": scanners.CHUNK_SIZE}
    body = scanners.export_body({"last_seen_days": "30"}, now=now)
    assert body["filters"] == {"last_assessed": int(datetime(2026, 11, 6, tzinfo=UTC).timestamp())}


@pytest.mark.asyncio
async def test_read_assets_runs_the_export_and_reads_every_chunk() -> None:
    client = _export({1: ASSETS[:2], 2: ASSETS[2:]})
    read = await scanners.read_assets(TOKEN, {}, limit=100, client=client, sleep=_no_sleep)
    assert read.error is None and read.total == 3 and not read.truncated
    assert [r["external_id"] for r in read.rows] == [AGENT_HOST, ROGUE, CLOUD]
    assert read.software_rows == 2 and set(read.software) == {AGENT_HOST}
    assert client.calls[0][0] == "POST" and "/assets/export" in client.calls[0][1]
    for row in read.rows:
        AssetEntry.model_validate(row)


@pytest.mark.asyncio
async def test_coverage_filter_skip_software_and_limit() -> None:
    read = await scanners.read_assets(
        TOKEN,
        {"scan_coverage": ["unauthenticated", "authenticated"], "skip_software": True},
        limit=1,
        client=_export({1: ASSETS}),
        sleep=_no_sleep,
    )
    assert read.total == 2 and read.truncated and [r["external_id"] for r in read.rows] == [ROGUE]
    assert read.software == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["ERROR", "CANCELLED", "QUEUED"])
async def test_an_unfinished_export_reads_nothing_so_nothing_is_retired(status: str) -> None:
    read = await scanners.read_assets(TOKEN, {}, limit=10, client=_export({1: ASSETS}, status), sleep=_no_sleep)
    assert read.error and read.rows == []


@pytest.mark.asyncio
@pytest.mark.parametrize("lost", ["chunks_failed", "chunks_cancelled"])
async def test_a_finished_export_with_lost_chunks_reads_nothing_so_nothing_is_retired(lost: str) -> None:
    client = _export({1: ASSETS}, "FINISHED", **{lost: [2]})
    read = await scanners.read_assets(TOKEN, {}, limit=10, client=client, sleep=_no_sleep)
    assert read.error and "incomplete" in read.error and read.rows == []


@pytest.mark.asyncio
async def test_a_refused_export_names_the_permission() -> None:
    client = _Client([("POST", "/assets/export", _Resp(403, {}))])
    read = await scanners.read_assets(TOKEN, {}, limit=10, client=client, sleep=_no_sleep)
    assert read.error and "Can View" in read.error and read.rows == []


@pytest.mark.asyncio
async def test_no_keys_reads_nothing() -> None:
    read = await scanners.read_assets("https://cloud.tenable.com||ak||", {}, limit=10, client=_Client([]))
    assert read.error == scanners.no_token_message("tenable")


@pytest.mark.asyncio
async def test_tags_are_groups_holding_their_assets() -> None:
    read = await scanners.read_groups(TOKEN, {}, limit=10, client=_export({1: ASSETS}), sleep=_no_sleep)
    assert read.error is None and read.total == 2
    names = [AssetGroupEntry.model_validate(r).name for r in read.rows]
    assert names == ["Tenable tag Location: Paris", "Tenable tag Owner: Network"]
    assert read.members["tenable:tag:t-1"] == [AGENT_HOST, ROGUE]
    assert read.members["tenable:tag:Owner:Network"] == [ROGUE]
    found = await scanners.read_groups(
        TOKEN, {"search": "owner"}, limit=10, client=_export({1: ASSETS}), sleep=_no_sleep
    )
    assert [r["external_id"] for r in found.rows] == ["tenable:tag:Owner:Network"]
