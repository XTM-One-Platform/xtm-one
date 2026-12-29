# SPDX-License-Identifier: Apache-2.0

"""#5458: one host held by OpenAEV and OpenCRQ is one inventory asset.

The rows are the records read on a production instance for the split host ``apac-au-worker-028``:
the OpenCRQ supporting asset beyond the first 500 details stood on its name alone, which never
matched the OpenAEV hostname ``worker-028.apac-au.filigran.io``.
"""

from __future__ import annotations

from typing import Any

import pytest

from app.integrations.providers.opencrq import supporting_assets
from app.services.ctem.repairs import upgrade_repairs as ctem_upgrade_repairs
from app.services.inventory import asset_identity as ident
from app.services.inventory import asset_store as store
from app.services.inventory import opencrq_detail_repair as repair
from app.services.inventory import query as q
from app.services.organization.profile import AssetEntry
from tests.opencrq_stub import stub_trpc

CRQ_ITEM = {
    "id": "c-028",
    "name": "apac-au-worker-028",
    "categoryId": "host",
    "subcategoryId": "server",
    "criticality": "high",
}
CRQ_DETAIL = {
    "id": "c-028",
    "properties": {"hostname": "worker-028.apac-au.filigran.io", "ipAddresses": ["51.161.174.34"]},
}
AEV_ROW = AssetEntry(
    name="apac-au-worker-028",
    category="host",
    subcategory="server",
    source="openaev",
    external_id="o-028",
    hostname="worker-028.apac-au.filigran.io",
    fqdn="worker-028.apac-au.filigran.io",
    ip=["51.161.174.34"],
).model_dump()


def _crq_row(detail: dict[str, Any] | None) -> dict[str, Any]:
    row = supporting_assets.supporting_asset_row(CRQ_ITEM, detail)
    assert row is not None
    return AssetEntry.model_validate(row).model_dump()


def test_the_recorded_split_reproduces_without_the_detail() -> None:
    # The OpenCRQ row as stored before #5458: no detail, its name as its only key.
    things = store.canonical_rows([_crq_row(None), AEV_ROW])
    assert len(things) == 2
    # Two one-source assets of one category with one name are named to the administrator now.
    for thing in things:
        assert [h["kind"] for h in thing["possible_matches"]] == ["name"]


def test_with_its_detail_the_opencrq_record_merges_on_the_fqdn() -> None:
    things = store.canonical_rows([_crq_row(CRQ_DETAIL), AEV_ROW])
    assert len(things) == 1
    assert sorted(s["source"] for s in things[0]["sources"]) == ["openaev", "opencrq"]
    assert {m["kind"] for m in things[0]["merged_on"]} >= {"fqdn"}
    assert things[0]["possible_matches"] == []


def test_every_detail_is_read_whatever_the_tenant_size() -> None:
    items = [{"id": f"a{i:05d}", "criticality": "low"} for i in range(3639)]
    order = supporting_assets.detail_order(items)
    assert len(order) == 3639 and len(set(order)) == 3639
    assert not hasattr(supporting_assets, "MAX_DETAIL_READS")


async def test_read_assets_reads_the_detail_past_the_old_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    listed = [
        {"id": f"p{i:04d}", "name": f"srv-{i}", "categoryId": "host", "criticality": "very_high"} for i in range(600)
    ]

    async def fake_trpc(
        base_url: str, headers: Any, procedure: str, what: str, *, input: Any = None, tenant_id: Any = None
    ) -> tuple[Any, str | None]:
        if procedure == "supportingAssets.listSupportingAssets":
            return {
                "items": listed[
                    (input["page"] - 1) * supporting_assets.PAGE_SIZE : input["page"] * supporting_assets.PAGE_SIZE
                ]
            }, None
        return {"id": input["id"], "properties": {"hostname": f"{input['id']}.example.io"}}, None

    stub_trpc(monkeypatch, fake_trpc)
    read = await supporting_assets.read_assets("https://crq", {}, "t", {})
    assert read.detailed == 600
    assert all(r.get("fqdn") for r in read.rows)


def test_name_hints_are_bounded_and_one_per_pair() -> None:
    rows: list[dict[str, Any]] = [
        {
            "canonical_key": f"k{i}",
            "name": "localhost",
            "fields": {"category": {"value": "host"}},
            "possible_matches": [],
        }
        for i in range(30)
    ]
    rows.append(
        {
            "canonical_key": "other",
            "name": "localhost",
            "fields": {"category": {"value": "identity"}},
            "possible_matches": [],
        }
    )
    store.name_possible_matches(rows)
    assert all(len(r["possible_matches"]) <= store.MAX_NAME_MATCHES for r in rows[:30])
    assert rows[-1]["possible_matches"] == []
    store.name_possible_matches(rows)
    assert len(rows[0]["possible_matches"]) == len({h["with"] for h in rows[0]["possible_matches"]})


def test_name_key_is_an_aggregation_field() -> None:
    assert "name_key" in q.ASSET_GROUP_FIELDS


def test_the_upgrade_repair_is_registered() -> None:
    assert repair.UPGRADE_REPAIR_VERSION == "5458"
    names = [name for name, _fn in ctem_upgrade_repairs._repairs()]
    assert "inventory-opencrq-detail-repair" in names
    assert names.index("inventory-opencrq-detail-repair") < names.index("ctem-vulnerability-backfill")


def test_identity_kinds_unchanged() -> None:
    # The fix reads more keys; it never widens what merges on a name alone.
    assert "name" not in ident.DEFAULT_KEY_ORDER
