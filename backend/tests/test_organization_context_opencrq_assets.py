# SPDX-License-Identifier: Apache-2.0

"""OpenCRQ supporting assets as an inventory ``assets`` source (#4193): mapping, filters, merge, wiring."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from app.integrations.providers.opencrq import supporting_assets
from app.services.inventory import asset_identity as ident
from app.services.inventory import platform_import as imp
from app.services.organization.profile import AssetEntry
from tests.opencrq_stub import stub_trpc

DATA = Path(__file__).parent / "data" / "opencrq"


def _recorded(name: str) -> dict[str, Any]:
    data: dict[str, Any] = json.loads((DATA / name).read_text())["data"]
    return data


def _row(item: dict[str, Any], detail: dict[str, Any] | None = None) -> dict[str, Any]:
    row = supporting_assets.supporting_asset_row(item, detail)
    assert row is not None
    return row


def test_opencrq_feeds_assets_with_its_filters() -> None:
    assert "opencrq" in imp.SECTION_SOURCES["assets"]
    assert imp.SECTION_SOURCES["primary_assets"] == ("opencrq",)
    assert imp.SOURCE_FILTERS[("assets", "opencrq")] == supporting_assets.FILTERS


def test_recorded_list_rows_map_to_asset_entries() -> None:
    items = _recorded("supportingAssets.listSupportingAssets.json")["items"]
    rows = [_row(i) for i in items]
    assert [r["name"] for r in rows] == ["#1 AI Meeting Note Taker - TeamsMaestro", "172.16.1.192"]
    first, second = (AssetEntry.model_validate(r) for r in rows)
    assert (first.source, first.external_id) == ("opencrq", "01a13a55-9f98-73bf-9161-d93ebadb133e")
    assert (first.category, first.subcategory, first.criticality) == ("identity", "service_account", "low")
    assert first.internet_facing == "unknown"
    assert first.criticality_derived is None
    # A nameless asset takes OpenCRQ's derived name; one it declares no level for reads the derived one (#7321).
    assert (second.category, second.subcategory, second.criticality) == ("generic_asset", "", "high")
    assert second.criticality_derived is not None
    assert second.criticality_derived.primary_assets == ["Internet Banking Portal"]


def test_detail_gives_identity_keys_typed_over_observed() -> None:
    detail = _recorded("supportingAssets.getSupportingAsset.hand-set.json")
    row = _row({"id": detail["id"]}, detail)
    entry = AssetEntry.model_validate(row)
    assert entry.name == "Renamed"
    # manualProperties.hostname (typed in OpenCRQ) wins over the observed one.
    assert entry.hostname == "srv-0412"
    assert entry.fqdn == ""
    assert (entry.category, entry.subcategory, entry.criticality, entry.internet_facing) == (
        "host",
        "server",
        "high",
        "no",
    )
    assert entry.asset_owner == "Jane Doe"


def test_identity_properties_and_url() -> None:
    row = _row(
        {
            "id": "a1",
            "name": "web",
            "categoryId": "web_application",
            "criticality": "very_high",
            "exposure": "internet_facing",
            "url": "https://shop.example.com",
        },
        {
            "properties": {
                "hostname": "web01.corp.example.com",
                "directoryDeviceId": "dev-1",
                "cloudResourceId": "arn:aws:ec2:x",
                "macAddresses": ["AA:BB:CC:DD:EE:FF"],
            }
        },
    )
    entry = AssetEntry.model_validate(row)
    assert (entry.hostname, entry.fqdn) == ("web01.corp.example.com", "web01.corp.example.com")
    assert (entry.device_id, entry.cloud_resource_id, entry.mac) == ("dev-1", "arn:aws:ec2:x", ["AA:BB:CC:DD:EE:FF"])
    assert (entry.url, entry.internet_facing, entry.criticality) == ("https://shop.example.com", "yes", "very_high")


def test_off_taxonomy_values_fall_back() -> None:
    row = _row(
        {"id": "a2", "name": "x", "categoryId": "spaceship", "subcategoryId": "server", "criticality": "extreme"}
    )
    assert (row["category"], row["subcategory"], row["criticality"]) == ("generic_asset", "", "unknown")
    assert supporting_assets.supporting_asset_row({"id": "a3"}) is None
    assert supporting_assets.supporting_asset_row({"name": "no id"}) is None


@pytest.mark.parametrize(
    ("criticality", "level", "expected"),
    [
        ("high", "", True),
        ("unknown", "", True),
        ("unknown", "low", False),
        ("medium", "high", False),
        ("very_high", "high", True),
    ],
)
def test_min_criticality(criticality: str, level: str, expected: bool) -> None:
    assert supporting_assets.criticality_kept(criticality, level) is expected


def test_filters_and_list_input() -> None:
    item = {"id": "a", "categoryId": "host", "subcategoryId": "server", "criticality": "medium"}
    assert supporting_assets.kept(item, {})
    assert not supporting_assets.kept(item, {"category": ["identity"]})
    assert not supporting_assets.kept(item, {"subcategory": "laptop"})
    assert not supporting_assets.kept(item, {"min_criticality": "high"})
    assert supporting_assets.list_input({"search": " srv ", "category": ["host"]}, 2) == {
        "page": 2,
        "limit": supporting_assets.PAGE_SIZE,
        "sortDesc": False,
        "search": "srv",
        "categoryId": "host",
    }
    assert "categoryId" not in supporting_assets.list_input({"category": ["host", "identity"]}, 1)


def test_details_read_most_critical_first() -> None:
    items: list[dict[str, Any]] = [
        {"id": "u", "criticality": "unknown"},
        {"id": "l", "criticality": "low"},
        {"id": "v", "criticality": "very_high"},
    ]
    assert supporting_assets.detail_order(items) == ["v", "l", "u"]


async def test_read_assets_pages_filters_and_details(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[str, dict[str, Any]]] = []
    page_one = [
        {"id": f"p{i}", "name": f"srv-{i}", "categoryId": "host", "criticality": "low"}
        for i in range(supporting_assets.PAGE_SIZE)
    ]
    page_two = [{"id": "hi", "name": "crown", "categoryId": "host", "criticality": "very_high"}]

    async def fake_trpc(
        base_url: str, headers: Any, procedure: str, what: str, *, input: Any = None, tenant_id: Any = None
    ) -> tuple[Any, str | None]:
        calls.append((procedure, input))
        if procedure == "supportingAssets.listSupportingAssets":
            return {
                "items": page_one if input["page"] == 1 else page_two,
                "total": supporting_assets.PAGE_SIZE + 1,
            }, None
        if input["id"] == "hi":
            return {"id": "hi", "properties": {"hostname": "crown.corp.example.com"}}, None
        return None, "boom"

    stub_trpc(monkeypatch, fake_trpc)
    read = await supporting_assets.read_assets("https://crq", {}, "t", {"min_criticality": "high"})
    assert read.error is None and read.total == supporting_assets.PAGE_SIZE + 1
    assert [r["external_id"] for r in read.rows] == ["hi"]
    assert read.rows[0]["fqdn"] == "crown.corp.example.com"
    assert read.detailed == 1
    assert [c[1]["page"] for c in calls if c[0].endswith("listSupportingAssets")] == [1, 2]


def test_merge_folds_opencrq_into_the_same_device_and_its_criticality_wins() -> None:
    crq_row = AssetEntry.model_validate(
        _row(
            {
                "id": "c1",
                "name": "SRV-0412",
                "categoryId": "host",
                "subcategoryId": "server",
                "criticality": "very_high",
            },
            {"properties": {"hostname": "srv-0412", "directoryDeviceId": "d-42"}},
        )
    ).model_dump()
    intune_row = AssetEntry(
        name="SRV-0412", category="host", source="intune", external_id="i1", device_id="d-42", criticality="unknown"
    ).model_dump()
    aev_row = AssetEntry(
        name="srv-0412", category="host", source="openaev", external_id="o1", hostname="srv-0412", criticality="low"
    ).model_dump()
    records = [ident.section_record("assets", r, index=i) for i, r in enumerate((crq_row, intune_row, aev_row))]
    # One canonical asset: OpenCRQ joins Intune on the device id and OpenAEV on the hostname.
    assert len(ident.match_records(records)) == 1
    assert ident.resolve_fields(records)["criticality"].value == "very_high"


def test_opencrq_unknown_never_overrides_a_known_criticality() -> None:
    crq_row = AssetEntry(
        name="srv", category="host", source="opencrq", external_id="c", criticality="unknown"
    ).model_dump()
    aev_row = AssetEntry(
        name="srv", category="host", source="openaev", external_id="o", criticality="medium"
    ).model_dump()
    records = [ident.section_record("assets", r, index=i) for i, r in enumerate((crq_row, aev_row))]
    assert ident.resolve_fields(records)["criticality"].value == "medium"
