# SPDX-License-Identifier: Apache-2.0

"""Outbound assets to OpenCRQ (#4230): the pure plan, the mapping and the deduplication guards."""

from __future__ import annotations

from typing import Any

import pytest

from app.services.inventory import outbound
from app.services.inventory import outbound_opencrq as crq

WEB: dict[str, Any] = {
    "name": "web-01",
    "category": "host",
    "criticality": "high",
    "internet_facing": "yes",
    "owner": "Ops",
    "tags": ["dmz"],
    "hostname": "web-01.acme.local",
    "ip": ["10.0.0.1"],
    "source": "manual",
}
WEB_AEV: dict[str, Any] = {
    "name": "WEB-01",
    "category": "generic_asset",
    "criticality": "unknown",
    "mac": ["aa:bb:cc:dd:ee:ff"],
    "source": "openaev",
}
DB: dict[str, Any] = {"name": "db-01", "category": "host", "criticality": "unknown", "source": "intune"}
FROM_CRQ: dict[str, Any] = {"name": "erp", "criticality": "very_high", "source": "opencrq", "external_id": "sa-9"}


def test_assets_can_sync_outbound_to_opencrq() -> None:
    assert outbound.supports("assets", "opencrq", outbound.OUTBOUND)
    assert outbound.directions("assets", "opencrq")[1] == ""
    # The primary assets sync both ways with OpenCRQ since #5263.
    assert outbound.supports("primary_assets", "opencrq", outbound.OUTBOUND)


def test_push_body_maps_the_merged_asset_and_never_states_unknown() -> None:
    body = crq.push_body("a1", [WEB, WEB_AEV])
    assert body == {
        "sourceAssetId": "a1",
        "name": "web-01",
        "categoryId": "host",
        "criticality": "high",
        "exposure": "internet_facing",
        "ownerName": "Ops",
        "tags": ["dmz"],
        "properties": {
            "hostname": "web-01.acme.local",
            "macAddresses": ["aa:bb:cc:dd:ee:ff"],
            "ipAddresses": ["10.0.0.1"],
        },
    }
    bare = crq.push_body("a2", [DB])
    assert bare is not None
    assert "criticality" not in bare and "exposure" not in bare


def test_an_asset_opencrq_alone_reported_is_never_pushed_back() -> None:
    assert crq.push_body("a3", [FROM_CRQ]) is None
    plan = crq.plan_opencrq_assets_outbound({"a3": [FROM_CRQ]}, {}, {})
    assert plan.skipped == ["erp"] and not plan.bodies and not plan.create


def test_first_run_creates_what_no_strong_key_links() -> None:
    plan = crq.plan_opencrq_assets_outbound({"a1": [WEB], "a2": [DB]}, {}, {})
    assert plan.platform == "opencrq"
    assert [n for n, _ in plan.create] == ["web-01", "db-01"]
    assert not plan.linked and not plan.delete


def test_a_strong_identity_key_links_to_the_existing_opencrq_asset() -> None:
    existing = [{"id": "sa-1", "name": "WEB01", "properties": {"hostname": "WEB-01.acme.local."}}]
    plan = crq.plan_opencrq_assets_outbound({"a1": [WEB]}, {}, crq.opencrq_identity_index(existing))
    assert plan.linked == [("a1", "sa-1")]
    assert plan.bodies["a1"]["supportingAssetId"] == "sa-1"
    assert not plan.create


def test_a_name_alone_never_links() -> None:
    existing = [{"id": "sa-2", "name": "db-01", "properties": {}}]
    plan = crq.plan_opencrq_assets_outbound({"a2": [DB]}, {}, crq.opencrq_identity_index(existing))
    assert not plan.linked
    assert [n for n, _ in plan.create] == ["db-01"]


def test_a_key_two_opencrq_assets_share_links_neither() -> None:
    existing = [
        {"id": "sa-1", "properties": {"hostname": "web-01.acme.local"}},
        {"id": "sa-7", "manualProperties": {"hostname": "web-01.acme.local"}},
    ]
    assert crq.opencrq_identity_index(existing) == {}


def test_url_keys_compare_on_host_and_path() -> None:
    assert crq.normalise_identity("url", "HTTPS://App.Acme.com/api/") == "app.acme.com/api"
    assert crq.normalise_identity("url", "app.acme.com/api") == "app.acme.com/api"


def test_second_run_updates_the_same_asset_after_a_rename() -> None:
    renamed = {**WEB, "name": "web-01-renamed"}
    plan = crq.plan_opencrq_assets_outbound({"a1": [renamed]}, {"a1": "sa-1"}, {})
    assert plan.update == [("sa-1", "web-01-renamed", "high")]
    assert plan.bodies["a1"]["supportingAssetId"] == "sa-1"
    assert not plan.create and not plan.delete


def test_an_asset_gone_or_filtered_out_is_withdrawn_only_when_this_sync_pushed_it() -> None:
    plan = crq.plan_opencrq_assets_outbound(
        {"a1": [WEB], "a2": [DB]}, {"a1": "sa-1", "a9": "sa-9"}, {}, {"criticality": ["high"]}
    )
    assert sorted(plan.delete) == [("a9", "sa-9")]
    assert list(plan.bodies) == ["a1"]


def test_the_withdrawal_preview_names_the_asset_not_its_uuid() -> None:
    plan = crq.plan_opencrq_assets_outbound(
        {"a1": [WEB], "a2": [DB]},
        {"a2": "sa-2", "a9": "sa-9", "a8": "sa-8"},
        {},
        {"criticality": ["high"]},
        crq.opencrq_asset_names([{"id": "sa-9", "name": "old-host"}, {"id": "sa-2", "name": "crq-db"}]),
    )
    rows = {d["asset_id"]: d for d in plan.summary()["delete"]}
    assert rows["a2"] == {"name": "db-01", "opencrq_asset_id": "sa-2", "asset_id": "a2"}
    assert rows["a9"]["name"] == "old-host"
    assert rows["a8"]["name"] == "a8"


def test_push_answers_keep_the_canonical_ids() -> None:
    answers = crq.push_answers(
        {
            "items": [
                {"sourceAssetId": "a1", "supportingAssetId": "sa-1", "outcome": "matched"},
                {"sourceAssetId": "a2", "supportingAssetId": "", "outcome": "created"},
            ]
        }
    )
    assert answers == {"a1": ("sa-1", "matched")}


@pytest.mark.asyncio
async def test_run_refuses_until_opencrq_serves_the_push_procedure(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services.inventory import opencrq_primary_assets as ocrq

    async def connection(_db: Any, _user: str) -> tuple[str, dict[str, str]]:
        return "https://crq.example", {}

    async def no_push(_base: str, _headers: Any) -> tuple[bool, bool, frozenset[str], frozenset[str]]:
        return False, False, frozenset(), frozenset()

    monkeypatch.setattr(ocrq, "_opencrq_connection", connection)
    monkeypatch.setattr(crq, "served_features", no_push)

    class Sync:
        section, source, filters, outbound_ids = "assets", "opencrq", {}, {"a1": "sa-1"}

    plan, ids = await outbound.run_outbound(None, Sync(), user_id=__import__("uuid").uuid4(), apply=True)  # type: ignore[arg-type]
    assert plan.error == crq.NEEDS_OPENCRQ
    assert ids == {"a1": "sa-1"}
