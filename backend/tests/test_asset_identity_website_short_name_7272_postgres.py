# SPDX-License-Identifier: Apache-2.0
"""An asset an older release made of a website and a device is split once, on PostgreSQL (#7272).

What hangs on it follows its records, an administrator's answer stays, and a sync stores what a rebuild stores.
"""

from __future__ import annotations

import logging
import random
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any

import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

import app.models  # noqa: F401 - registers every mapper on Base.metadata
from app.models.exposure_finding import ExposureFinding
from app.models.organization import Organization
from app.models.organization_asset import OrganizationAsset, OrganizationAssetSoftware
from app.models.organization_asset_owner import OrganizationAssetOwner
from app.models.organization_asset_record import OrganizationAssetRecord
from app.models.organization_profile import OrganizationProfileRecord
from app.services import exposure_finding_assets as finding_links
from app.services import exposure_findings as ef
from app.services.inventory import asset_owners as owners
from app.services.inventory import asset_records as records
from app.services.inventory import asset_store as store
from tests.scratch_database import ALL_TABLES, scratch_database

pytestmark = pytest.mark.integration

COMPUTER: dict[str, Any] = {
    "source": "defender",
    "external_id": "d-1",
    "name": "dell",
    "hostname": "dell",
    "category": "host",
    "software": [{"vendor": "Oracle", "product": "MySQL", "version": "8.0.11"}],
}
SITE: dict[str, Any] = {
    "source": "openaev",
    "external_id": "w-1",
    "name": "dell.apps.example.io",
    "fqdn": "dell.apps.example.io",
    "category": "web_application",
    "criticality": "very_high",
}
REFS = [{"source": r["source"], "external_id": r["external_id"]} for r in (COMPUTER, SITE)]


@asynccontextmanager
async def _organization() -> AsyncIterator[tuple[async_sessionmaker[AsyncSession], uuid.UUID]]:
    async with scratch_database("sitename", tables=ALL_TABLES, extensions=("vector",)) as db:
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


async def _older_store(session: AsyncSession, org: uuid.UUID) -> uuid.UUID:
    """The one asset an older release stored: matched while the computer's category said nothing."""
    await _sync(session, org, [COMPUTER | {"category": "generic_asset"}, SITE])
    [merged] = (await session.execute(select(OrganizationAsset.id))).scalars()
    for table in ("organization_asset_records", "organization_asset_sources"):
        await session.execute(
            text(
                f"UPDATE {table} SET fields = fields || jsonb_build_object('category', 'host') "  # noqa: S608
                "WHERE external_id = 'd-1'"
            )
        )
    await session.execute(text("UPDATE organization_asset_records SET category = 'host' WHERE external_id = 'd-1'"))
    await session.commit()
    session.expire_all()
    return merged


async def _stored(session: AsyncSession) -> dict[str, tuple[uuid.UUID, str]]:
    rows = await session.execute(
        select(OrganizationAssetRecord.external_id, OrganizationAsset.id, OrganizationAsset.canonical_key).join(
            OrganizationAsset, OrganizationAsset.id == OrganizationAssetRecord.asset_id
        )
    )
    return {external_id: (asset_id, key) for external_id, asset_id, key in rows.all()}


async def test_the_upgrade_splits_the_asset_once_and_what_hangs_on_it_follows(caplog: pytest.LogCaptureFixture) -> None:
    person = uuid.uuid4()
    async with _organization() as (sessions, org), sessions() as session:
        merged = await _older_store(session, org)
        key = (await _stored(session))["d-1"][1]
        await owners.set_owner(session, org, "asset", key, owners.OwnerRef(user_id=person), actor="sam")
        await records.set_primary_asset_links(session, org, "Billing", ["dell.apps.example.io"])
        found = {
            e: [ef.FindingRow(asset_key=e, finding_key=cve, kind="vulnerability", severity="high")]
            for e, cve in (("d-1", "CVE-2026-0001"), ("w-1", "CVE-2026-0002"))
        }
        for provider, external_id in (("defender", "d-1"), ("openaev", "w-1")):
            done = await ef.record(
                session,
                organization_id=org,
                provider=provider,
                source_kind="sync",
                integration_id="i",
                rows={external_id: found[external_id]},
                now=datetime.now(UTC),
            )
            assert done.errors == 0
        await session.commit()
        assert set((await session.execute(select(ExposureFinding.asset_id))).scalars()) == {merged}

        assert await store.has_conflicting_hostname_merge(session, org)
        with caplog.at_level(logging.INFO, logger="app.services.inventory.asset_records"):
            assert await store.rebuild_if_needed(session, org)
        await session.commit()
        assert "1 asset(s) before, 2 after, 1 split" in caplog.text

        after = await _stored(session)
        assert after["d-1"] == (merged, key) and after["w-1"][0] != merged
        assert not await store.needs_upgrade_rebuild(session, org)
        assert not await store.rebuild_if_needed(session, org)

        computer = await store.get_asset(session, org, after["d-1"][0])
        site = await store.get_asset(session, org, after["w-1"][0])
        assert computer is not None and site is not None
        assert [m["with"] for m in computer["possible_matches"]] == [after["w-1"][1]]
        assert [m["with"] for m in site["possible_matches"]] == [key]
        assert "very_high" not in str(computer["fields"].get("criticality")) and "very_high" in str(site)
        assert "billing" in str(site).lower() and "billing" not in str(computer).lower()
        # The asset that keeps its id keeps the owner a person set on it.
        owned = (await session.execute(select(OrganizationAssetOwner.subject_key))).scalars().all()
        assert owned == [key]
        assert set((await session.execute(select(OrganizationAssetSoftware.asset_id))).scalars()) == {merged}
        # The findings of a split asset are owed a link, which the hourly pass writes from their source reference.
        await finding_links.link_pending(session)
        links = await session.execute(select(ExposureFinding.asset_key, ExposureFinding.asset_id))
        assert {k: a for k, a in links.all()} == {e: a for e, (a, _k) in after.items()}


async def test_an_administrators_merge_survives_the_rebuild_and_the_next_sync() -> None:
    async with _organization() as (sessions, org), sessions() as session:
        await _older_store(session, org)
        await store.record_decision(session, org, kind="merge", records=REFS)
        await session.commit()
        assert not await store.needs_upgrade_rebuild(session, org)
        await records.rebuild_from_records(session, org)
        await _sync(session, org, [COMPUTER | {"criticality": "low"}])
        assert len({a for a, _k in (await _stored(session)).values()}) == 1


async def test_a_sync_row_by_row_stores_what_a_rebuild_stores_in_any_order() -> None:
    rows = [
        COMPUTER,
        SITE,
        SITE | {"external_id": "w-2", "name": "dell.other.example.io", "fqdn": "dell.other.example.io"},
        {"source": "sentinelone", "external_id": "s-1", "name": "dell", "category": "host"},
        {"source": "openaev", "external_id": "h-1", "name": "dell.corp.example.io", "category": "host"},
        {"source": "csv", "external_id": "c-1", "name": "dell"},
    ]
    shuffled = random.Random(7272)  # noqa: S311 - a fixed seed, for the order of the records
    for _ in range(3):
        shuffled.shuffle(rows)
        async with _organization() as (sessions, org), sessions() as session:
            await _sync(session, org, rows)
            incremental = await _stored(session)
            assert len({incremental[e][0] for e in ("d-1", "s-1", "h-1", "c-1")}) == 1
            assert len({a for a, _k in incremental.values()}) == 3
            assert not await store.needs_upgrade_rebuild(session, org)
            await records.rebuild_from_records(session, org)
            assert await _stored(session) == incremental
