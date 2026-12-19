"""#6248 on PostgreSQL: the exposure findings counts kept on write equal a raw count, whatever is written.

The by-day chart and the Sources intake read ``exposure_finding_counts`` instead of grouping
``exposure_findings`` per page load. Seeded findings over many days, providers, integrations and states;
the counts rebuilt; then inserts, sightings, closings, re-keys and deletes: after each step
``findings_by_day`` and ``intake_counts`` answer exactly what the former raw aggregate answers, and the
number of statements does not grow with the data.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import event, func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

import app.models  # noqa: F401 - registers every mapper on Base.metadata
from app.core.database import Base
from app.models.exposure_finding import ExposureFinding as F
from app.models.organization import Organization
from app.services import exposure_finding_counts as counts
from app.services import exposure_findings as ef
from tests.scratch_database import ScratchDatabase, scratch_database

pytestmark = pytest.mark.integration

ROWS = 5_000


@asynccontextmanager
async def _database() -> AsyncIterator[tuple[ScratchDatabase, uuid.UUID, AsyncSession]]:
    tables = [Base.metadata.tables["exposure_findings"], Base.metadata.tables["exposure_finding_counts"]]
    async with scratch_database("counts6248", tables=tables) as db:
        org = uuid.uuid4()
        async with db.sessions() as session:
            session.add(Organization(id=org, name="A", role="primary", relationship=None))
            await session.commit()
        async with db.engine.begin() as conn:
            await conn.execute(
                text(
                    "INSERT INTO exposure_findings (id, organization_id, source_provider, source_kind, integration_id,"
                    " asset_key, finding_key, kind, state, title, main_value, identity_keys, asset_quality,"
                    " asset_id, first_seen_at, last_seen_at, created_at, updated_at)"
                    " SELECT gen_random_uuid(), :org, (ARRAY['tenable','defender','github'])[1 + g % 3], 'sync',"
                    " (ARRAY['', 'Int-1', 'int-2', 'int-3'])[1 + g % 4],"
                    " CASE WHEN g % 7 = 0 THEN 'CVE-2020-' || g ELSE 'host-' || g END, 'F-' || g,"
                    " (ARRAY['vulnerability','secret','exposure'])[1 + g % 3],"
                    " CASE WHEN g % 5 = 0 THEN 'fixed' ELSE 'open' END, 'Finding ' || g, 'F-' || g, '[]', 'weak',"
                    " CASE WHEN g % 11 = 0 THEN gen_random_uuid() END,"
                    " now() - (g % 70) * interval '1 day' - (g % 24) * interval '1 hour',"
                    " now() - (g % 40) * interval '1 day' + (g % 13) * interval '1 minute', now(), now()"
                    " FROM generate_series(1, :n) AS g"
                ),
                {"org": org, "n": ROWS},
            )
            # last_seen_at never before first_seen_at
            await conn.execute(
                text("UPDATE exposure_findings SET last_seen_at = first_seen_at WHERE last_seen_at < first_seen_at")
            )
        async with db.engine.connect() as conn:
            await conn.run_sync(lambda sync_conn: counts.rebuild(sync_conn.engine))
        async with db.sessions() as session:
            yield db, org, session


async def _raw_by_day(session: AsyncSession, org: uuid.UUID, since: datetime) -> list[dict[str, Any]]:
    day = func.date_trunc("day", func.timezone("UTC", F.first_seen_at))
    rows = (
        await session.execute(
            select(day, F.kind, F.source_provider, func.count(), func.count().filter(F.state != "open"))
            .where(F.organization_id == org, F.last_seen_at >= since, F.first_seen_at >= since)
            .group_by(day, F.kind, F.source_provider)
        )
    ).all()
    return sorted(
        (
            {
                "day": at.replace(tzinfo=UTC).isoformat(),
                "kind": kind,
                "provider": provider,
                "count": int(n),
                "closed": int(gone),
            }
            for at, kind, provider, n, gone in rows
        ),
        key=lambda r: (r["day"], r["kind"], r["provider"]),
    )


async def _raw_intake(session: AsyncSession, org: uuid.UUID) -> dict[str, dict[str, Any]]:
    since = datetime.now(UTC) - timedelta(days=30)
    rows = (
        await session.execute(
            select(F.integration_id, func.count(), func.max(F.last_seen_at))
            .where(F.organization_id == org, F.state == "open", F.last_seen_at >= since, ef.on_an_asset())
            .group_by(F.integration_id)
        )
    ).all()
    return {str(i).lower(): {"findings_30d": int(n), "last_seen_at": at.isoformat()} for i, n, at in rows if i}


async def _assert_exact(session: AsyncSession, org: uuid.UUID) -> None:
    midnight = datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=59)
    for since in (midnight, midnight + timedelta(hours=7, minutes=13)):
        got = sorted(
            await ef.findings_by_day(session, org, since=since), key=lambda r: (r["day"], r["kind"], r["provider"])
        )
        assert got == await _raw_by_day(session, org, since)
    intake = await ef.intake_counts(session, org)
    raw = await _raw_intake(session, org)
    assert intake == raw


async def test_the_counts_equal_a_raw_count_after_the_rebuild_and_every_write() -> None:
    async with _database() as (db, org, session):
        await _assert_exact(session, org)
        now = datetime.now(UTC)
        async with db.engine.begin() as conn:
            # New findings, a sighting today, findings closed and reopened, a re-key, an asset link, deletes.
            await conn.execute(
                text(
                    "INSERT INTO exposure_findings (id, organization_id, source_provider, source_kind, integration_id,"
                    " asset_key, finding_key, kind, state, title, main_value, identity_keys, asset_quality,"
                    " first_seen_at, last_seen_at, created_at, updated_at)"
                    " SELECT gen_random_uuid(), :org, 'tenable', 'sync', 'int-9', 'new-' || g, 'N-' || g,"
                    " 'vulnerability', 'open', 'New', 'N', '[]', 'weak', :now, :now, :now, :now"
                    " FROM generate_series(1, 50) AS g"
                ),
                {"org": org, "now": now},
            )
            await conn.execute(
                text("UPDATE exposure_findings SET last_seen_at = :now WHERE finding_key LIKE 'F-1%'"), {"now": now}
            )
            await conn.execute(text("UPDATE exposure_findings SET state = 'fixed' WHERE finding_key LIKE 'F-2%'"))
            await conn.execute(text("UPDATE exposure_findings SET state = 'open' WHERE finding_key LIKE 'F-35%'"))
            await conn.execute(
                text("UPDATE exposure_findings SET integration_id = 'int-7' WHERE finding_key LIKE 'F-4%'")
            )
            await conn.execute(
                text("UPDATE exposure_findings SET asset_id = gen_random_uuid() WHERE asset_key LIKE 'CVE-%1'")
            )
            await conn.execute(text("UPDATE exposure_findings SET title = 'renamed' WHERE finding_key LIKE 'F-6%'"))
            await conn.execute(text("DELETE FROM exposure_findings WHERE finding_key LIKE 'F-8%'"))
        await _assert_exact(session, org)
        # A later sighting the same UTC day: no count moves, the last sighting does (review of #6260).
        later = now + timedelta(seconds=30) if (now + timedelta(seconds=30)).date() == now.date() else now
        async with db.engine.begin() as conn:
            await conn.execute(
                text("UPDATE exposure_findings SET last_seen_at = :later WHERE finding_key = 'N-7'"), {"later": later}
            )
        intake = await ef.intake_counts(session, org)
        assert intake["int-9"]["last_seen_at"] == later.isoformat()
        await _assert_exact(session, org)


async def test_a_rebuild_is_idempotent_and_leaves_no_zero_noise_in_the_answers() -> None:
    async with _database() as (db, org, session):
        async with db.engine.connect() as conn:
            await conn.run_sync(lambda sync_conn: counts.rebuild(sync_conn.engine))
            assert await conn.run_sync(counts.triggers_present)
        await _assert_exact(session, org)
        async with db.engine.begin() as conn:
            await conn.execute(text("DELETE FROM exposure_findings"))
        assert await ef.findings_by_day(session, org, since=datetime.now(UTC) - timedelta(days=60)) == []
        assert await ef.intake_counts(session, org) == {}


async def test_the_statement_count_does_not_grow_with_the_findings() -> None:
    async with _database() as (db, org, session):
        seen: list[str] = []

        def _count(*_args: Any) -> None:
            seen.append("x")

        event.listen(db.engine.sync_engine, "before_cursor_execute", _count)
        try:
            await ef.findings_by_day(session, org, since=datetime.now(UTC) - timedelta(days=60))
            await ef.intake_counts(session, org)
        finally:
            event.remove(db.engine.sync_engine, "before_cursor_execute", _count)
        assert len(seen) <= 5


async def test_the_boot_step_is_a_no_op_without_the_findings_table(monkeypatch: pytest.MonkeyPatch) -> None:
    """A database whose schema steps were skipped has no ``exposure_findings``: nothing to lock or count."""
    from app.core import migrations

    async with scratch_database("counts6248_bare", tables=(), bind_app_sessions=False) as db:
        monkeypatch.setattr(migrations, "engine", db.engine)
        await migrations._ensure_exposure_finding_counts()
        async with db.engine.connect() as conn:
            assert (await conn.execute(text("SELECT to_regclass('exposure_findings')"))).scalar() is None
