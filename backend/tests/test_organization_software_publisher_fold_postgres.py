# SPDX-License-Identifier: Apache-2.0

"""#4119 on PostgreSQL: one product, two vendor spellings, one software; search and lookup read it whole."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import app.models  # noqa: F401 - registers every mapper on Base.metadata
import pytest
from app.models.organization import Organization
from app.models.organization_asset import (OrganizationAssetSoftware,
                                           OrganizationSoftware,
                                           OrganizationSoftwareVersion)
from app.models.organization_profile import OrganizationProfileRecord
from app.services.inventory import asset_store as store
from app.services.inventory import query
from app.services.inventory import software_store as sw
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from tests.scratch_database import ALL_TABLES, scratch_database

pytestmark = pytest.mark.integration


def _host(n: int, vendor: str, product: str, version: str, source: str) -> dict[str, Any]:
    return {
        "name": f"ws-{source}-{n:02d}",
        "category": "host",
        "source": source,
        "external_id": f"{source}-{n}",
        "software": [{"vendor": vendor, "product": product, "version": version}],
    }


ROWS = [
    *(_host(n, "", "Google Chrome", "131.0", "openaev") for n in range(4)),
    *(_host(n, "Google LLC", "Google Chrome", "159.0", "intune") for n in range(2)),
    _host(9, "", "@types/chrome", "0.0.1", "openaev"),
    _host(10, "", "com.android.chrome", "120", "openaev"),
    _host(11, "Acme Corp", "Agent", "1.0", "openaev"),
    _host(12, "Globex", "Agent", "2.0", "openaev"),
]


@asynccontextmanager
async def _database() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    async with scratch_database("orgsoftware4119", tables=ALL_TABLES, extensions=("vector",)) as db:
        yield db.sessions


async def _setup(session: AsyncSession, rows: list[dict[str, Any]]) -> uuid.UUID:
    org = Organization(id=uuid.uuid4(), name="A", role="primary", relationship=None)
    session.add(org)
    await session.flush()
    session.add(
        OrganizationProfileRecord(organization_id=org.id, revision=1, profile={"assets_exposure": rows}, source="api")
    )
    await session.flush()
    await store.ensure_built(session)
    await session.commit()
    return org.id


async def test_one_product_two_vendors_is_one_software_and_every_read_counts_it_whole() -> None:
    async with _database() as sessions, sessions() as session:
        org = await _setup(session, ROWS)
        chrome = await query.get_software(session, org, "Google Chrome")
        running = await query.find_assets_running(session, org, product="Google Chrome", limit=50)
        found = await query.search_software(session, org, query="chrome", limit=5)
        agents = await query.get_software(session, org, "Agent")
        unlinked = (
            await session.execute(
                select(OrganizationAssetSoftware.id).where(OrganizationAssetSoftware.software_version_id.is_(None))
            )
        ).all()
    assert chrome is not None and not chrome.get("ambiguous")
    assert chrome["name"] == "Google Chrome" and chrome["vendor"] == "Google LLC"
    assert chrome["asset_count"] == running["total"] == 6
    assert {v["version"]: v["asset_count"] for v in chrome["versions"]} == {"131.0": 4, "159.0": 2}
    assert found["items"][0]["name"] == "Google Chrome"
    # Same tier (contains) and one asset each: the tie falls to name_key, whose order is the
    # database collation's ('@' is ignored by a linguistic collation), so only membership is asserted.
    assert {i["name"] for i in found["items"][1:3]} == {"@types/chrome", "com.android.chrome"}
    # Two publishers sharing a product name stay two software, answered as candidates.
    assert agents is not None and agents["ambiguous"] is True
    assert sorted(c["name"] for c in agents["candidates"]) == ["Acme Corp Agent", "Globex Agent"]
    assert unlinked == []


async def test_twins_stored_before_the_fold_merge_once_into_the_record_of_the_known_vendor() -> None:
    async with _database() as sessions, sessions() as session:
        org = await _setup(session, ROWS)
        kept = (
            await session.execute(
                select(OrganizationSoftware).where(OrganizationSoftware.product_key == "google chrome")
            )
        ).scalar_one()
        # A store synced before #4119: the record keyed by the raw vendor, and a vendorless twin.
        kept.vendor_key = "google llc"
        twin = OrganizationSoftware(
            id=uuid.uuid4(),
            organization_id=org,
            vendor="",
            product="Google Chrome",
            vendor_key="",
            product_key="google chrome",
            name="Google Chrome",
            name_key="google chrome",
            origin="synced",
        )
        session.add(twin)
        await session.flush()
        session.add(
            OrganizationSoftwareVersion(id=uuid.uuid4(), organization_id=org, software_id=twin.id, version="131.0")
        )
        await session.commit()
        assert await sw.has_unfolded_publisher_record(session, org)
        assert await store.rebuild_if_needed(session, org)
        await session.commit()
        left = (
            (
                await session.execute(
                    select(OrganizationSoftware).where(OrganizationSoftware.product_key == "google chrome")
                )
            )
            .scalars()
            .all()
        )
        probe_after = await sw.has_unfolded_publisher_record(session, org)
        detail = await sw.get_software(session, org, kept.id)
    assert [(s.id, s.vendor_key) for s in left] == [(kept.id, "google")]
    assert not probe_after
    assert detail is not None and detail["asset_count"] == 6


async def _stale_store(session: AsyncSession) -> uuid.UUID:
    """An organization whose store an older release built: one record keyed by a raw publisher."""
    org = await _setup(session, ROWS)
    kept = (
        await session.execute(select(OrganizationSoftware).where(OrganizationSoftware.product_key == "google chrome"))
    ).scalar_one()
    kept.vendor_key = "google llc"
    await session.commit()
    # An older release wrote the record: this process never saw the store clean (#4162).
    store._CLEAN_SINCE.pop(org, None)
    return org


async def test_a_read_of_a_stale_store_never_rebuilds_in_its_own_transaction(monkeypatch: pytest.MonkeyPatch) -> None:
    """#4138: a read schedules the upgrade rebuild and answers at once; it never deletes the assets itself."""
    scheduled: list[uuid.UUID] = []
    monkeypatch.setattr(store, "schedule_upgrade_rebuild", scheduled.append)
    async with _database() as sessions:
        async with sessions() as session:
            org = await _stale_store(session)
            asset_ids = set((await session.execute(select(store.OrganizationAsset.id))).scalars())
        async with sessions() as session:
            assert await store.ensure_built(session, org) == org
            page = await store.list_assets(session, org)
            running = await query.find_assets_running(session, org, product="Google Chrome", limit=50)
            same_ids = set((await session.execute(select(store.OrganizationAsset.id))).scalars())
            assert session.in_transaction()
            await session.rollback()
    assert scheduled == [org]
    assert page.total == len(asset_ids) and same_ids == asset_ids
    assert running["total"] == 6


async def test_a_read_answers_while_another_writer_holds_the_organization_lock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#4138: a rebuild running under the organization lock no longer makes a read wait for the lock."""
    from app.services.inventory import asset_records as records
    from sqlalchemy import text

    monkeypatch.setattr(store, "schedule_upgrade_rebuild", lambda org: None)
    async with _database() as sessions:
        async with sessions() as session:
            org = await _stale_store(session)
        async with sessions() as holder, sessions() as reader:
            await records.lock_organization(holder, org)
            await reader.execute(text("SET LOCAL statement_timeout = '2s'"))
            assert await store.ensure_built(reader, org) == org
            asset = (await store.list_assets(reader, org)).items[0]
            detail = await store.get_asset(reader, org, uuid.UUID(asset["id"]))
            # The background rebuild does not wait either: the lock is held, it leaves it to the holder.
            assert not await store.rebuild_if_needed(reader, org, wait=False)
            await holder.rollback()
    assert detail is not None


async def test_the_background_rebuild_commits_once_and_clears_every_probe(monkeypatch: pytest.MonkeyPatch) -> None:
    """#4138: the scheduled rebuild runs in its own committed session; the next read finds nothing to do."""
    import app.core.database as database

    async with _database() as sessions:
        async with sessions() as session:
            org = await _stale_store(session)
        monkeypatch.setattr(database, "async_session", sessions)
        task = store.schedule_upgrade_rebuild(org)
        assert task is not None and store.schedule_upgrade_rebuild(org) is task
        await task
        async with sessions() as session:
            assert not await store.needs_upgrade_rebuild(session, org)
            assert not await store.rebuild_if_needed(session, org)
            keys = (
                await session.execute(
                    select(OrganizationSoftware.vendor_key).where(OrganizationSoftware.product_key == "google chrome")
                )
            ).scalars()
            assert list(keys) == ["google"]
