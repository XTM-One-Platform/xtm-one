"""#4027: an OpenAEV agentless asset keeps its IPs on its inventory record, and a case naming one drops it.

A web application OpenAEV created by DNS enumeration is agentless: no hostname, no
platform, category ``WEB_APPLICATION``. Both ``/api/endpoints/search`` and
``/api/assets/search`` answer its ``asset_ips`` (openaev #10334); the import keeps them,
falls back on ``asset_seen_ip`` when the list is empty, and the CTEM reconcile no longer
calls that address a host missing from the inventory.
"""

from __future__ import annotations

from datetime import date
from typing import Any

import pytest

from app.integrations.providers.openaev import inventory_reads
from app.services.ctem.scoping import scope_gate as gate
from app.services.inventory import platform_import as imp
from app.services.organization import profile as oc

IP = "207.148.96.56"
WEB_APP = {
    "asset_id": "w-4027",
    "asset_name": "validation.poc-tokyo.example.io",
    "asset_category": "WEB_APPLICATION",
    "asset_status": "agentless",
    "asset_hostname": None,
    "endpoint_platform": None,
    "asset_ips": [IP],
    "asset_seen_ip": None,
    "asset_mac_addresses": [],
}


def _search_stub(monkeypatch: pytest.MonkeyPatch, rows: dict[str, list[dict[str, Any]]]) -> None:
    async def fake_search(base_url, headers, path, filter_group, text=""):
        return imp.ReadResult(rows=[dict(r) for r in rows[path]], total=len(rows[path]))

    monkeypatch.setattr(inventory_reads, "_openaev_search", fake_search)


@pytest.mark.parametrize(
    ("endpoint_rows", "asset_rows"),
    [
        # The unified inventory answers it (asset_type ``asset``).
        ([], [{**WEB_APP, "asset_type": "asset"}]),
        # The endpoints search answers it (asset_type ``endpoint``), the unified copy deduplicated.
        ([{**WEB_APP, "asset_type": "endpoint"}], [{**WEB_APP, "asset_type": "endpoint"}]),
    ],
    ids=["assets-search", "endpoints-search"],
)
async def test_an_agentless_web_application_keeps_its_ips_from_both_searches(
    monkeypatch: pytest.MonkeyPatch, endpoint_rows: list[dict[str, Any]], asset_rows: list[dict[str, Any]]
) -> None:
    _search_stub(monkeypatch, {"/api/endpoints/search": endpoint_rows, "/api/assets/search": asset_rows})
    read = await inventory_reads._openaev_inventory("https://aev", {}, None)
    assert [r["asset_id"] for r in read.rows] == ["w-4027"]
    entry = inventory_reads.openaev_asset(read.rows[0])
    assert entry is not None
    assert entry.ip == [IP]
    assert entry.category == "web_application"
    assert entry.hostname == "" and entry.os_family == ""


def test_the_seen_ip_stands_in_when_the_ip_list_is_empty() -> None:
    entry = inventory_reads.openaev_asset({**WEB_APP, "asset_ips": [], "asset_seen_ip": IP})
    assert entry is not None and entry.ip == [IP]
    # The list wins when both are set.
    both = inventory_reads.openaev_asset({**WEB_APP, "asset_ips": ["10.0.0.1"], "asset_seen_ip": IP})
    assert both is not None and both.ip == ["10.0.0.1"]
    none = inventory_reads.openaev_asset({**WEB_APP, "asset_ips": [], "asset_seen_ip": ""})
    assert none is not None and none.ip == []


def _facts(evidence: dict[str, Any]) -> gate.SignalFacts:
    return gate.SignalFacts(
        trigger_path="surface_drift",
        lens="outside",
        subject_kind="asset",
        subject_ref="exposed service",
        source_provider="openaev",
        source_external_id="finding-4027",
        evidence=evidence,
    )


def test_a_case_naming_the_ip_of_an_inventory_record_does_not_list_it_as_not_in_inventory() -> None:
    entry = inventory_reads.openaev_asset({**WEB_APP, "asset_type": "asset"})
    assert entry is not None
    before = oc.OrganizationProfile(assets_exposure=[entry.model_copy(update={"ip": []})])
    after = oc.OrganizationProfile(assets_exposure=[entry])
    facts = _facts({"ips": [IP, "198.51.100.9"]})
    assert gate.resolve(before, facts).unmatched_assets == [IP, "198.51.100.9"]
    assert gate.resolve(after, facts).unmatched_assets == ["198.51.100.9"]
    record = gate.decide(after, facts, today=date(2026, 12, 6)).record
    assert IP not in record["reconcile"]["unmatched_assets"]
