# SPDX-License-Identifier: Apache-2.0

"""#6614: every record of a merged asset names its link, on PostgreSQL, at the scale of a large inventory.

2,500 linked assets of two records each, among 10,000 others; one in ten shares its old name with another asset.
The reads added to ``load_index`` stay at three statements, one array parameter each, and answer from an index.
"""

from __future__ import annotations

import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import Any

import pytest
from sqlalchemy import event, insert, text
from sqlalchemy.ext.asyncio import AsyncSession

import app.models  # noqa: F401 - registers every mapper on Base.metadata
from app.models.organization import Organization
from app.models.organization_asset import OrganizationAsset
from app.models.organization_asset_record import (
    OrganizationAssetIdentifier,
    OrganizationAssetRecord,
    OrganizationPrimaryAssetLink,
)
from app.services.ctem.assets import primary_assets as pa
from tests.scratch_database import ALL_TABLES, scratch_database

pytestmark = pytest.mark.integration

LINKED = 2_500
OTHERS = 10_000
SHARED = LINKED // 10
#: Far above what the three reads take (about 0.05 s), far below the statement timeout of #6247.
MAX_SECONDS = 5.0


@contextmanager
def _statements(session: AsyncSession) -> Iterator[list[tuple[str, float]]]:
    seen: list[tuple[str, float]] = []
    started: list[float] = []

    def before(*_args: Any) -> None:
        started.append(time.monotonic())

    def after(_conn: Any, _cursor: Any, statement: str, *_args: Any) -> None:
        seen.append((statement, time.monotonic() - started.pop()))

    engine = session.bind.sync_engine
    event.listen(engine, "before_cursor_execute", before)
    event.listen(engine, "after_cursor_execute", after)
    try:
        yield seen
    finally:
        event.remove(engine, "before_cursor_execute", before)
        event.remove(engine, "after_cursor_execute", after)


async def _fleet(session: AsyncSession) -> uuid.UUID:
    org = Organization(id=uuid.uuid4(), name="A", role="primary", relationship=None)
    session.add(org)
    await session.flush()
    assets: list[dict[str, Any]] = []
    records: list[dict[str, Any]] = []
    identifiers: list[dict[str, Any]] = []
    links: list[dict[str, Any]] = []

    def record(asset_id: uuid.UUID, source: str, name: str, day: int, **fields: Any) -> uuid.UUID:
        record_id = uuid.uuid4()
        records.append(
            {
                "id": record_id,
                "organization_id": org.id,
                "source": source,
                "external_id": f"{source}-{asset_id}",
                "asset_id": asset_id,
                "name": name,
                "name_key": name,
                "category": "host",
                "fields": {"hostname": name, "padding": "x" * 400, **fields},
                "last_seen_at": datetime(2026, 12, day, tzinfo=UTC),
            }
        )
        identifiers.append({"organization_id": org.id, "record_id": record_id, "kind": "hostname", "value": name})
        return record_id

    def asset(name: str) -> uuid.UUID:
        asset_id = uuid.uuid4()
        assets.append(
            {
                "id": asset_id,
                "organization_id": org.id,
                "canonical_key": str(asset_id),
                "name": name,
                "name_key": name,
                "fields": {},
            }
        )
        return asset_id

    for i in range(LINKED):
        asset_id = asset(f"new-{i}")
        old = record(asset_id, "openaev", f"old-{i}", 1, os_version="10.0.17763.1")
        record(asset_id, "defender", f"new-{i}", 20, os_version="10.0.17763.9500", os_family="Windows")
        links.append({"organization_id": org.id, "primary_asset_key": "billing", "record_id": old})
    for i in range(OTHERS):
        name = f"old-{i}" if i < SHARED else f"other-{i}"
        record(asset(name), "intune", name, 10)
    await session.execute(insert(OrganizationAsset), assets)
    await session.execute(insert(OrganizationAssetRecord), records)
    await session.execute(insert(OrganizationAssetIdentifier), identifiers)
    await session.execute(insert(OrganizationPrimaryAssetLink), links)
    await session.commit()
    for table in ("organization_assets", "organization_asset_records", "organization_asset_identifiers"):
        await session.execute(text(f"ANALYZE {table}"))
    await session.commit()
    return org.id


async def test_the_names_of_2500_linked_assets_are_read_by_three_bounded_statements() -> None:
    async with (
        scratch_database("ctemnames6614", tables=ALL_TABLES, extensions=("vector",)) as db,
        db.sessions() as session,
    ):
        org = await _fleet(session)
        started = time.monotonic()
        with _statements(session) as seen:
            index = await pa.load_index(session, org)
        took = time.monotonic() - started
        assert len(index.reachers) == LINKED and len(index.namesakes) == SHARED and not index.truncated
        reacher = next(r for r in index.reachers if r.name == "new-300")
        assert {"old-300", "new-300"} <= reacher.keys
        assert (reacher.os_family, reacher.os_builds) == ("Windows", {"10.0.17763.9500"})
        assert [h["asset"] for h in index.reach([], ["new-300"], keys_only=True)] == ["new-300"]
        assert [h["asset"] for h in index.reach([], ["old-300"], keys_only=True)] == ["new-300"]
        assert index.reach([], ["old-3"], keys_only=True) == [], "another asset holds the name too"

        added = [(sql, s) for sql, s in seen if "asset_name" in sql or "organization_asset_identifiers" in sql]
        assert len(added) == 3
        seconds = sum(s for _, s in added)
        assert seconds < MAX_SECONDS, f"load_index {took:.3f} s, added reads {[round(s, 3) for _, s in added]}"

        with _statements(session) as seen:
            narrow = await pa.load_index(session, org, primary_asset_key="billing")
        assert narrow.supporting([], ["old-3"], "billing", keys_only=True) == []
        assert len([s for s, _ in seen if "asset_name" in s or "organization_asset_identifiers" in s]) == 3


async def test_a_namesake_linked_to_another_primary_asset_counts_as_linked() -> None:
    async with (
        scratch_database("ctemnames6614b", tables=ALL_TABLES, extensions=("vector",)) as db,
        db.sessions() as session,
    ):
        org = await _fleet(session)
        other = (
            await session.execute(
                text(
                    "SELECT id FROM organization_asset_records "
                    "WHERE organization_id = :org AND source = 'intune' AND name = 'old-3'"
                ),
                {"org": org},
            )
        ).scalar_one()
        session.add(OrganizationPrimaryAssetLink(organization_id=org, primary_asset_key="payroll", record_id=other))
        await session.commit()
        whole = await pa.load_index(session, org)
        assert set(whole.totals([], ["old-3"], keys_only=True)) == {"billing", "payroll"}
        narrow = await pa.load_index(session, org, primary_asset_key="billing")
        assert [r["asset"] for r in narrow.supporting([], ["old-3"], "billing", keys_only=True)] == ["new-3"]
