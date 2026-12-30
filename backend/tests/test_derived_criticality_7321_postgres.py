# SPDX-License-Identifier: Apache-2.0

"""#7321 on PostgreSQL: a derived criticality through the sync, the merge and the readers of the raw records."""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from sqlalchemy import event, func, select

from app.integrations.providers.opencrq.supporting_assets import supporting_asset_row
from app.models.ctem_case import CtemCase
from app.models.ctem_signal import CtemSignal
from app.models.organization_asset import OrganizationAsset
from app.models.organization_asset_record import OrganizationAssetRecord
from app.services.ctem.assets import device_versions
from app.services.ctem.assets.primary_assets import primary_asset_supporters
from app.services.ctem.cases import case_owner
from app.services.inventory import asset_records as records
from app.services.inventory import asset_store as store
from app.services.inventory import platform_import as imp
from app.services.organization.profile import AssetEntry
from tests.test_asset_identity_replaced_edr_record_6627_postgres import _organization

pytestmark = pytest.mark.integration


def _asset(level: str | None, name: str = "srv-1", declared: str = "unknown") -> AssetEntry:
    origins = [{"primaryAssetName": "Payments"}]
    derived = {
        "level": level,
        "criterion": "availability" if level else None,
        "criteria": [{"criterion": "availability", "level": level, "origins": origins}] if level else [],
    }
    row = supporting_asset_row(
        {
            "id": f"crq-{name}",
            "name": name,
            "categoryId": "host",
            "criticality": declared,
            "derivedCriticality": derived,
        }
    )
    return AssetEntry.model_validate(row)


async def _sync(session: Any, *assets: AssetEntry) -> Any:
    read = imp.ReadResult(rows=list(assets), total=len(assets))
    plan = await imp._plan_on_records(
        session, "assets", "opencrq", read, remove_gone=False, excluded_ids=None, sync_id="s1"
    )
    assert plan is not None
    if plan.has_writes:
        await imp.apply_record_import(session, plan, actor="sync:s1")
    await session.commit()
    session.expire_all()
    return plan


async def _shown(session: Any) -> dict[str, Any]:
    [asset] = (await session.execute(select(OrganizationAsset))).scalars()
    value: dict[str, Any] = asset.fields["criticality"]
    return value


async def test_the_asset_follows_the_derived_level_at_each_sync() -> None:
    async with _organization() as (sessions, org), sessions() as session:
        await _sync(session, _asset("high"))
        shown = await _shown(session)
        assert (shown["value"], shown["source"]) == ("high", "opencrq")
        assert shown["derived"]["criterion"] == "availability" and shown["derived"]["primary_assets"] == ["Payments"]
        [asset_id] = (await session.execute(select(OrganizationAsset.id))).scalars()
        page = await store.get_asset(session, org, asset_id)
        assert page is not None and page["fields"]["criticality"]["derived"]["primary_assets_total"] == 1

        assert (await _sync(session, _asset("high"))).updated == [], "the same answer writes nothing"

        await _sync(session, _asset("low"))
        assert (await _shown(session))["value"] == "low"
        await _sync(session, _asset(None))
        shown = await _shown(session)
        assert shown["value"] == "unknown" and "derived" not in shown


async def test_a_record_stored_before_is_unchanged_when_nothing_is_derived() -> None:
    async with _organization() as (sessions, _org), sessions() as session:
        await _sync(session, _asset(None, declared="low"))
        [record] = (await session.execute(select(OrganizationAssetRecord))).scalars()
        assert "criticality_derived" not in record.fields
        plan = await _sync(session, _asset(None, declared="low"))
        assert plan.updated == [] and plan.unchanged == ["srv-1"]


async def test_the_readers_of_the_raw_records_with_a_typed_low_and_a_derived_very_high() -> None:
    async with _organization() as (sessions, org), sessions() as session:
        typed = {"source": "manual", "external_id": "m-1", "name": "srv-1", "category": "host", "criticality": "low"}
        await records.upsert_records(
            session, org, [typed | {"os_family": "Windows", "os_version": "10.0"}], origin="api", actor="sam"
        )
        await session.commit()
        await records.set_primary_asset_links(session, org, "Payments", ["srv-1"])
        await session.commit()
        _ids, before, *_ = await case_owner._case_assets(session, org, ["srv-1"])

        await _sync(session, _asset("very_high"))
        assert (await _shown(session))["value"] == "low"
        _ids, after, *_ = await case_owner._case_assets(session, org, ["srv-1"])
        assert after == before, "a derived level moves no case to another owner"

        supporters = await primary_asset_supporters(session, org, "Payments", sort="criticality", descending=True)
        assert supporters["items"] and {r["criticality"] for r in supporters["items"]} == {"low"}

        labels = device_versions.Labels(products=("none",), declared=(), families=("Windows",), system=True, by_ref={})
        groups = await device_versions.read_groups(session, org, device_versions.InventoryDevices(), labels, None)
        assert [rank for g in groups for rank, _asset_id in g.devices] == [1]


async def test_a_large_sync_opens_no_case_and_raises_no_signal() -> None:
    """The first sync after the upgrade: every asset goes from unknown to a derived level at once."""
    names = [f"srv-{i:04}" for i in range(1500)]
    async with _organization() as (sessions, _org), sessions() as session:
        statements = 0

        def count(*_args: Any) -> None:
            nonlocal statements
            statements += 1

        await _sync(session, *(_asset(None, n) for n in names))
        engine = (await session.connection()).engine.sync_engine
        event.listen(engine, "before_cursor_execute", count)
        try:
            plan = await _sync(session, *(_asset("high", n) for n in names))
        finally:
            event.remove(engine, "before_cursor_execute", count)
        assert len(plan.updated) == len(names) and not plan.new
        levels = select(func.count()).where(OrganizationAsset.fields["criticality"]["value"].astext == "high")
        assert (await session.execute(levels)).scalar_one() == len(names)
        for model in (CtemCase, CtemSignal):
            assert (await session.execute(select(func.count()).select_from(model))).scalar_one() == 0
        assert statements < len(names), f"{statements} statements: the pass works in batches, never one per asset"


async def test_the_owner_pass_reads_a_case_without_a_derived_level_as_before() -> None:
    async with _organization() as (sessions, org), sessions() as session:
        await _sync(session, _asset("very_high", declared="medium"))
        _ids, rank, *_ = await case_owner._case_assets(session, org, ["srv-1"])
        assert list(rank.values()) == [case_owner.criticality_rank("medium")]
        assert isinstance(next(iter(rank)), uuid.UUID)
