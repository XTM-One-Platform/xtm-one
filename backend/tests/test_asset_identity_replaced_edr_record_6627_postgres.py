# SPDX-License-Identifier: Apache-2.0
"""One asset for a computer its EDR lists under several record ids, on PostgreSQL (#6627).

A row-by-row sync stores what a rebuild stores in any order, what hangs on an asset follows its records when
assets join and part, a store an older release built is matched again once, and a replaced record raises nothing.
"""

from __future__ import annotations

import random
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

import app.models  # noqa: F401 - registers every mapper on Base.metadata
from app.models.exposure_finding import ExposureFinding
from app.models.organization import Organization
from app.models.organization_asset import OrganizationAsset, OrganizationAssetSoftware
from app.models.organization_asset_owner import OrganizationAssetOwner
from app.models.organization_asset_record import OrganizationAssetIdentifier, OrganizationAssetRecord
from app.models.organization_profile import OrganizationProfileRecord
from app.services import ctem_case_assets as case_assets
from app.services import ctem_case_rescope as rescope
from app.services import ctem_inventory_staleness as staleness
from app.services import ctem_sensor_coverage as coverage
from app.services import exposure_finding_assets as links
from app.services import exposure_findings as ef
from app.services.ctem.assets import live_devices
from app.services.inventory import asset_owners as owners
from app.services.inventory import asset_records as records
from app.services.inventory import asset_store as store
from tests.scratch_database import ALL_TABLES, scratch_database

pytestmark = pytest.mark.integration

NOW = datetime.now(UTC)
NULL = "00000000-0000-0000-0000-000000000000"


def _at(days: float) -> str:
    return (NOW - timedelta(days=days)).isoformat()


def _row(
    source: str, external_id: str, name: str, last: float, first: float | None = None, **keys: Any
) -> dict[str, Any]:
    row = {"source": source, "external_id": external_id, "name": name, "category": "host", "last_seen": _at(last)}
    return row | ({"first_seen": _at(first)} if first is not None else {}) | keys


def _software(version: str) -> list[dict[str, str]]:
    return [{"vendor": "Oracle", "product": "MySQL", "version": version}]


OLD = _row("defender", "d-1", "pc-1", 118, 390, device_id="aad-1", software=_software("8.0.11"))
MID = _row("defender", "d-2", "pc-2", 40, 117.9, device_id="aad-1", sensor_status="active")
LIVE = _row("defender", "d-3", "pc-3", 0.1, 39.9, device_id="aad-1", software=_software("8.0.23"))
EIGHT = [
    OLD,
    MID,
    LIVE,
    _row("intune", "i-1", "pc-3", 0.2, device_id="aad-1", serial="SER-1"),
    _row("openaev", "a-1", "pc-1", 0.1, edr_reference="d-3"),
    _row("openaev", "a-2", "pc-old", 40, edr_reference="d-2"),
    _row("opencrq", "q-1", "pc-1", 1, device_id="aad-1"),
    _row("opencrq", "q-2", "pc-3", 1, device_id="aad-1"),
]


@asynccontextmanager
async def _organization() -> AsyncIterator[tuple[async_sessionmaker[AsyncSession], uuid.UUID]]:
    async with scratch_database("replacededr", tables=ALL_TABLES, extensions=("vector",)) as db:
        async with db.sessions() as session:
            org = Organization(id=uuid.uuid4(), name="A", role="primary", relationship=None)
            session.add(org)
            await session.flush()
            session.add(OrganizationProfileRecord(organization_id=org.id, revision=1, profile={}, source="api"))
            await session.commit()
            org_id = org.id
        yield db.sessions, org_id


async def _sync(session: AsyncSession, org: uuid.UUID, rows: list[dict[str, Any]]) -> None:
    for row in rows:
        await records.upsert_records(session, org, [row], origin="sync:s", actor="sync")
    await session.commit()


async def _stored(session: AsyncSession) -> dict[str, set[str]]:
    rows = await session.execute(
        select(OrganizationAsset.canonical_key, OrganizationAssetRecord.external_id).join(
            OrganizationAsset, OrganizationAsset.id == OrganizationAssetRecord.asset_id
        )
    )
    out: dict[str, set[str]] = {}
    for key, external_id in rows.all():
        out.setdefault(key, set()).add(external_id)
    return out


async def _asset_of(session: AsyncSession, external_id: str) -> tuple[uuid.UUID, str]:
    query = (
        select(OrganizationAsset.id, OrganizationAsset.canonical_key)
        .join(OrganizationAssetRecord, OrganizationAssetRecord.asset_id == OrganizationAsset.id)
        .where(OrganizationAssetRecord.external_id == external_id)
    )
    asset_id, key = (await session.execute(query)).one()
    return asset_id, key


async def _owner(session: AsyncSession, key: str) -> uuid.UUID | None:
    query = select(OrganizationAssetOwner.owner_user_id).where(OrganizationAssetOwner.subject_key == key)
    return (await session.execute(query)).scalar_one_or_none()


def _undated(row: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in row.items() if k != "first_seen"}


async def test_a_sync_row_by_row_stores_what_a_rebuild_stores_in_any_order() -> None:
    other = _row("defender", "d-7", "pc-7", 0.1, 90, device_id="aad-7")
    clones = [_row("defender", f"c-{n}", "vdi", 0.1, 90 + n, device_id="aad-c") for n in range(2)]
    rows = [*EIGHT, other, *clones]
    shuffled = random.Random(6627)  # noqa: S311 - a fixed seed, for the order of the records
    for _ in range(4):
        shuffled.shuffle(rows)
        async with _organization() as (sessions, org), sessions() as session:
            await _sync(session, org, rows)
            incremental = await _stored(session)
            groups = sorted(incremental.values(), key=len)
            assert groups[-1] == {r["external_id"] for r in EIGHT} and [len(g) for g in groups] == [1, 1, 1, 8]
            assert not await store.needs_upgrade_rebuild(session, org)
            await records.rebuild_from_records(session, org)
            await session.commit()
            assert await _stored(session) == incremental
            versions = (await session.execute(select(OrganizationAssetSoftware.version))).scalars().all()
            assert versions == ["8.0.23"]


@pytest.mark.parametrize("rebuild", [False, True])
@pytest.mark.parametrize("owned", ["d-1", "d-3"])
async def test_owner_and_findings_follow_a_join_and_a_later_split(owned: str, rebuild: bool) -> None:
    person = uuid.uuid4()
    async with _organization() as (sessions, org), sessions() as session:
        await _sync(session, org, [_undated(OLD), _undated(LIVE)])
        before = {e: await _asset_of(session, e) for e in ("d-1", "d-3")}
        await owners.set_owner(session, org, "asset", before[owned][1], owners.OwnerRef(user_id=person), actor="sam")
        rows = {
            e: [ef.FindingRow(asset_key=e, finding_key=f"CVE-2026-000{e[-1]}", kind="vulnerability", severity="high")]
            for e in ("d-1", "d-3")
        }
        done = await ef.record(
            session,
            organization_id=org,
            provider="defender",
            source_kind="sync",
            integration_id="i",
            rows=rows,
            now=NOW,
        )
        assert done.errors == 0
        await session.commit()

        await _sync(session, org, [OLD, LIVE])
        joined, key = await _asset_of(session, "d-3")
        assert (await _asset_of(session, "d-1"))[0] == joined and joined in {a for a, _k in before.values()}
        assert await _owner(session, key) == person
        assert set((await session.execute(select(ExposureFinding.asset_id))).scalars()) == {joined}
        # The findings of the record the computer no longer reports under are not the asset's.
        page = await links.list_for_assets(session, org, joined)
        assert [i["finding_key"] for i in page["items"]] == ["CVE-2026-0003"] and page["total"] == 1

        refs = [{"source": "defender", "external_id": e} for e in ("d-1", "d-3")]
        await store.record_decision(session, org, kind="split", records=refs)
        if rebuild:
            await records.rebuild_from_records(session, org)
        await session.commit()
        after = {e: await _asset_of(session, e) for e in ("d-1", "d-3")}
        assert {e: k for e, (_a, k) in after.items()} == {e: k for e, (_a, k) in before.items()}
        other = "d-3" if owned == "d-1" else "d-1"
        assert await _owner(session, after[owned][1]) == person and await _owner(session, after[other][1]) is None
        await links.link_pending(session)
        found = await session.execute(select(ExposureFinding.asset_key, ExposureFinding.asset_id))
        assert {key: asset_id for key, asset_id in found.all()} == {e: a for e, (a, _k) in after.items()}
        # A sync and a rebuild keep the administrator's answer.
        await _sync(session, org, [{**LIVE, "last_seen": _at(0)}])
        await records.rebuild_from_records(session, org)
        assert len(await _stored(session)) == 2


async def test_the_owner_of_the_asset_that_stays_is_never_replaced() -> None:
    kept, left = uuid.uuid4(), uuid.uuid4()
    async with _organization() as (sessions, org), sessions() as session:
        await _sync(session, org, [_undated(OLD), _undated(LIVE)])
        for external_id, person in (("d-1", kept), ("d-3", left)):
            key = (await _asset_of(session, external_id))[1]
            await owners.set_owner(session, org, "asset", key, owners.OwnerRef(user_id=person), actor="sam")
        await _sync(session, org, [OLD, LIVE])
        stays = await _asset_of(session, "d-3")
        assert await _owner(session, stays[1]) == (kept if stays == await _asset_of(session, "d-1") else None)


async def test_primary_asset_links_of_both_assets_stay_on_their_records() -> None:
    async with _organization() as (sessions, org), sessions() as session:
        await _sync(session, org, [_undated(OLD), _undated(LIVE)])
        await records.set_primary_asset_links(session, org, "Billing", ["pc-1"])
        await records.set_primary_asset_links(session, org, "Payroll", ["pc-3"])
        await _sync(session, org, [OLD, LIVE])
        asset = await store.get_asset(session, org, (await _asset_of(session, "d-3"))[0])
        assert asset is not None and {"billing", "payroll"} <= set(str(asset).lower().replace("'", " ").split())


async def test_an_open_case_on_the_name_the_computer_had_finds_the_joined_asset() -> None:
    async with _organization() as (sessions, org), sessions() as session:
        await _sync(session, org, [OLD, LIVE])
        joined, _key = await _asset_of(session, "d-3")
        rows: list[dict[str, Any]] = [{"name": name} for name in ("pc-1", "pc-3", "pc-9")]
        await case_assets.resolve_named_rows(session, org, rows)
        assert [r.get("asset_id") for r in rows] == [str(joined), str(joined), None]
        hosts = await case_assets.name_candidates(session, org, ["pc-1", "pc-3"])
        assert {asset_id for hits in hosts.values() for asset_id, _name in hits} == {str(joined)} and len(hosts) == 2


async def test_an_older_store_is_matched_again_once() -> None:
    async with _organization() as (sessions, org), sessions() as session:
        await _sync(session, org, [_undated(OLD), _undated(LIVE)])
        # What another release wrote: the date is on the record and its asset was not matched on it.
        for table in ("organization_asset_records", "organization_asset_sources"):
            for row in (OLD, LIVE):
                await session.execute(
                    text(
                        f"UPDATE {table} SET fields = fields || jsonb_build_object('first_seen', CAST(:at AS text)) "  # noqa: S608
                        "WHERE external_id = :ref"
                    ),
                    {"at": row["first_seen"], "ref": row["external_id"]},
                )
        await session.commit()
        session.expire_all()
        assert await store.has_unjoined_chain(session, org)
        assert await store.rebuild_if_needed(session, org)
        await session.commit()
        assert len(await _stored(session)) == 1
        assert not await store.rebuild_if_needed(session, org)


async def test_live_clones_and_a_split_never_ask_for_a_rebuild() -> None:
    clones = [_row("defender", f"c-{n}", f"vdi-{n}", 0.1, 90, device_id="aad-c") for n in range(2)]
    async with _organization() as (sessions, org), sessions() as session:
        await _sync(session, org, [*clones, OLD, LIVE])
        refs = [{"source": "defender", "external_id": e} for e in ("d-1", "d-3")]
        await store.record_decision(session, org, kind="split", records=refs)
        await session.commit()
        assert len(await _stored(session)) == 4
        assert not await store.needs_upgrade_rebuild(session, org)


async def test_the_null_device_id_an_older_release_kept_is_dropped_once() -> None:
    async with _organization() as (sessions, org), sessions() as session:
        await _sync(session, org, [_row(s, f"{s}-1", s, 1, device_id=NULL) for s in ("defender", "opencrq")])
        for record_id in (await session.execute(select(OrganizationAssetRecord.id))).scalars().all():
            session.add(
                OrganizationAssetIdentifier(organization_id=org, record_id=record_id, kind="device_id", value=NULL)
            )
        await session.commit()
        assert await store.rebuild_if_needed(session, org)
        await session.commit()
        assert len(await _stored(session)) == 2 and not await store.rebuild_if_needed(session, org)


async def test_a_replaced_record_raises_no_stale_asset_and_no_blind_spot() -> None:
    async with _organization() as (sessions, org), sessions() as session:
        await _sync(session, org, EIGHT)
        page = await staleness._read_page(session, org, None, 50)
        for row in page:
            row.sync_id = ""
        since = NOW - timedelta(days=14)
        live = await live_devices.live_devices(session, org, page, since=since)
        found, counts = staleness.findings(page, [], now=NOW, stale_days=14, live=live)
        assert found == [] and counts["superseded_by_live_record"] == 3
        # The live record stopped too: it is the only one that is stale.
        late = NOW + timedelta(days=60)
        live = await live_devices.live_devices(session, org, page, since=late - timedelta(days=14))
        stale, _counts = staleness.findings(page, [], now=late, stale_days=14, live=live)
        assert {r.external_id for r, _d, _e in stale} == {"d-3", "i-1", "a-1", "q-1", "q-2"}
        devices = await coverage._read_devices(session, org, None, 50)
        seen = await coverage._sensor_seen(session, org, devices)
        assert coverage.findings(devices, seen, now=NOW, stale_days=14) == []


async def test_an_open_gap_of_the_asset_that_disappeared_is_judged_on_the_joined_one() -> None:
    async with _organization() as (sessions, org), sessions() as session:
        await _sync(session, org, [_undated(MID), _undated(LIVE), _row("openaev", "a-2", "pc-old", 40)])
        gone, _key = await _asset_of(session, "a-2")
        record_id = (
            await session.execute(
                select(OrganizationAssetRecord.id).where(OrganizationAssetRecord.external_id == "a-2")
            )
        ).scalar_one()
        await _sync(session, org, [MID, LIVE, _row("openaev", "a-2", "pc-old", 40, edr_reference="d-2")])
        joined, _key = await _asset_of(session, "a-2")
        assert joined != gone and joined == (await _asset_of(session, "d-3"))[0]
        signal = SimpleNamespace(
            trigger_path="blind_spot",
            dedupe_key=f"blind_spot:xtm_one:no_sensor:asset:{gone}",
            evidence={"record_id": str(record_id)},
        )
        context = await rescope._coverage_context(session, org, [signal])
        assert context is not None
        seen = context.sensor_seen[f"asset:{gone}"]
        assert seen is not None and seen > NOW - timedelta(days=1)
