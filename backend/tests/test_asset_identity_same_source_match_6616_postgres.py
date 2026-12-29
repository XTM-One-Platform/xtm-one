# SPDX-License-Identifier: Apache-2.0
"""The possible matches of a machine one source lists twice, on PostgreSQL (#6616).

A row-by-row sync and a full rebuild store the same matches in any record order, an
administrator's split removes them, a store an older release built is matched again once,
and the coverage pass reads them.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

import app.models  # noqa: F401 - registers every mapper on Base.metadata
from app.models.organization import Organization
from app.models.organization_asset import OrganizationAsset
from app.models.organization_asset_record import OrganizationAssetRecord
from app.models.organization_profile import OrganizationProfileRecord
from app.services.ctem.cases import sensor_coverage as coverage
from app.services.inventory import asset_records as records
from app.services.inventory import asset_store as store
from tests.scratch_database import ALL_TABLES, scratch_database

pytestmark = pytest.mark.integration

MAC = "f8:fe:5e:42:33:80"
NOW = datetime.now(UTC)


def _row(source: str, external_id: str, name: str, *, days: int = 1, **keys: Any) -> dict[str, Any]:
    seen = (NOW - timedelta(days=days)).isoformat()
    return {"source": source, "external_id": external_id, "name": name, "category": "host", "last_seen": seen, **keys}


LAPTOP = [
    _row("defender", "d-new", "lapt-new", device_id="aad-new"),
    _row("intune", "i-1new", "lapt-new", device_id="aad-new", serial="SER-1", mac=[MAC]),
    _row("defender", "d-old", "lapt-old", device_id="aad-old", days=40),
    _row("intune", "i-2old", "lapt-old", device_id="aad-old", serial="SER-1", mac=[MAC], ip=["10.0.0.5"]),
    _row("openaev", "a-1", "lapt-old", mac=[MAC]),
    _row("openaev", "a-2", "lapt-new", mac=[MAC], ip=["10.0.0.5"]),
]


@asynccontextmanager
async def _organization() -> AsyncIterator[tuple[async_sessionmaker[AsyncSession], uuid.UUID]]:
    async with scratch_database("samesource", tables=ALL_TABLES, extensions=("vector",)) as db:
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
        await records.upsert_records(session, org, [row], origin="sync", actor="sync")
    await session.commit()


async def _stored(session: AsyncSession) -> dict[str, list[dict[str, str]]]:
    rows = await session.execute(select(OrganizationAsset.canonical_key, OrganizationAsset.possible_matches))
    return {key: matches for key, matches in rows.all()}


async def _asset_of(session: AsyncSession, external_id: str) -> uuid.UUID:
    query = select(OrganizationAssetRecord.asset_id).where(OrganizationAssetRecord.external_id == external_id)
    asset_id = (await session.execute(query)).scalar_one()
    assert asset_id is not None
    return asset_id


async def test_a_sync_row_by_row_stores_what_a_rebuild_stores_in_any_order() -> None:
    answers = []
    for rows in (LAPTOP, LAPTOP[::-1], [*LAPTOP[3:], *LAPTOP[:3]]):
        async with _organization() as (sessions, org), sessions() as session:
            await _sync(session, org, rows)
            incremental = await _stored(session)
            assert not await store.has_unnamed_same_machine(session, org)
            await records.rebuild_from_records(session, org)
            await session.commit()
            assert await _stored(session) == incremental
            answers.append(incremental)
    assert len(answers[0]) == 3 and all(answers[0].values())
    assert answers[0] == answers[1] == answers[2]


async def test_a_split_removes_every_match_of_the_pair_and_asks_for_no_rebuild() -> None:
    pair = [LAPTOP[0], _row("defender", "d-2", "lapt-new", device_id="aad-new", ip=["10.0.0.5"])]
    pair[0] = {**pair[0], "ip": ["10.0.0.5"]}
    async with _organization() as (sessions, org), sessions() as session:
        await _sync(session, org, pair)
        assert all({h["kind"] for h in m} == {"device_id", "name", "ip"} for m in (await _stored(session)).values())
        refs = [{"source": r["source"], "external_id": r["external_id"]} for r in pair]
        await store.record_decision(session, org, kind="split", records=refs)
        await session.commit()
        assert list((await _stored(session)).values()) == [[], []]
        assert not await store.has_unnamed_same_machine(session, org)


async def test_a_store_an_older_release_built_is_matched_again_once() -> None:
    async with _organization() as (sessions, org), sessions() as session:
        await _sync(session, org, LAPTOP)
        expected = await _stored(session)
        await session.execute(update(OrganizationAsset).values(possible_matches=[]))
        await session.commit()
        assert await store.rebuild_if_needed(session, org)
        await session.commit()
        assert await _stored(session) == expected
        assert not await store.rebuild_if_needed(session, org)


async def test_the_null_device_id_names_nothing_and_asks_for_no_rebuild() -> None:
    null = "00000000-0000-0000-0000-000000000000"
    async with _organization() as (sessions, org), sessions() as session:
        await _sync(session, org, [_row("defender", f"d-{n}", f"pc-{n}", device_id=null) for n in range(3)])
        assert list((await _stored(session)).values()) == [[], [], []]
        assert not await store.rebuild_if_needed(session, org)


async def test_the_pass_reads_a_reconciliation_and_never_a_blind_spot() -> None:
    async with _organization() as (sessions, org), sessions() as session:
        await _sync(session, org, LAPTOP)
        lone, old = await _asset_of(session, "a-2"), await _asset_of(session, "d-old")
        devices = await coverage._read_devices(session, org, None, 50)
        seen = await coverage._sensor_seen(session, org, devices)
        matches = {
            **await coverage.match_sensors(session, org, coverage._unsensored(devices, seen)),
            **await coverage.replacing_sensors(
                session, org, coverage._silenced(devices, seen, NOW - timedelta(days=14))
            ),
        }
    found = coverage.findings(devices, seen, now=NOW, stale_days=14, matches=matches)
    assert {(r.asset_id, detail) for r, detail, _e in found} == {(lone, "merge_candidate"), (old, "merge_candidate")}
