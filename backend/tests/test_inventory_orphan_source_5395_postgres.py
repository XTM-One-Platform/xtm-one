"""#5395 on PostgreSQL: a platform's rows always have a sync, and a purge removes them.

- Deleting a repeating inbound sync with "keep the rows" stops it as a Once sync: still listed,
  its rows and stamp kept, editable (no dead-end source with Delete as its only action).
- A Once sync kept with its rows is refused (422): it is deleted with them.
- A purge deletes the rows in the asset records (count before / after), the source's other
  syncs' rows and a person's rows kept.
- The ``w5395orphsync01`` migration gives the rows no live sync stamped a Once sync, and that Once
  sync deleted with its rows clears the source.
- The orphan-source purge (a source no sync feeds) removes every row past the profile's 5,000 cap, and
  a purge that leaves rows answers 409, never a success.
"""

from __future__ import annotations

import importlib.util
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from fastapi import HTTPException
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

import app.models  # noqa: F401 - registers every mapper on Base.metadata
from app.api.v1 import organization_profile as api
from app.models.organization import Organization
from app.models.organization_asset_record import OrganizationAssetRecord
from app.models.organization_profile import OrganizationContextSync, OrganizationProfileRecord
from app.models.user import User
from app.services.inventory import asset_records as records
from tests.scratch_database import ALL_TABLES, scratch_database

pytestmark = pytest.mark.integration

_REVISION = (
    Path(__file__).resolve().parents[1] / "alembic" / "versions" / ("w5395orphsync01_adopt_rows_without_a_live_sync.py")
)


def _host(i: int, *, sync_id: str = "") -> dict[str, Any]:
    return {
        "name": f"host-{i:03d}",
        "category": "host",
        "source": "defender",
        "external_id": f"m-{i}",
        "sync_id": sync_id,
    }


@asynccontextmanager
async def _database() -> AsyncIterator[Any]:
    async with scratch_database("orphansync", tables=ALL_TABLES, extensions=("vector",)) as db:
        yield db


async def _setup(
    sessions: async_sessionmaker[AsyncSession], *, frequency: str, rows: int = 3, sync_stamp: bool = True
) -> tuple[uuid.UUID, User, uuid.UUID]:
    """The primary organization with *rows* Defender hosts written by one inbound sync, and a hand row."""
    async with sessions() as session:
        admin = User(
            id=uuid.uuid4(), email=f"admin-{uuid.uuid4().hex[:8]}@test.local", full_name="A", hashed_password="x"
        )
        org = Organization(id=uuid.uuid4(), name="A", role="primary", relationship=None)
        sync = OrganizationContextSync(
            id=uuid.uuid4(), section="assets", source="defender", direction="inbound", frequency=frequency
        )
        session.add_all([admin, org, sync])
        await session.flush()
        stamp = str(sync.id) if sync_stamp else ""
        assets = [_host(i, sync_id=stamp) for i in range(rows)] + [{"name": "typed-01", "category": "host"}]
        session.add(
            OrganizationProfileRecord(
                organization_id=org.id, revision=1, profile={"assets_exposure": assets}, source="api"
            )
        )
        await session.flush()
        assert await records.ensure_records(session, org.id) == org.id
        await session.commit()
        return org.id, admin, sync.id


async def _count(session: AsyncSession, org: uuid.UUID, source: str) -> int:
    rec = OrganizationAssetRecord
    return int(
        (
            await session.execute(
                select(func.count()).select_from(rec).where(rec.organization_id == org, rec.source == source)
            )
        ).scalar_one()
    )


async def test_deleting_a_daily_sync_that_keeps_its_rows_leaves_it_listed_as_once_and_editable() -> None:
    async with _database() as db:
        org, admin, sync_id = await _setup(db.sessions, frequency="daily")
        async with db.sessions() as session:
            await api.delete_organization_sync(sync_id, rows="leave", db=session, admin=admin)
        async with db.sessions() as session:
            kept = await session.get(OrganizationContextSync, sync_id)
            count = await _count(session, org, "defender")
    assert kept is not None, "the sync stays listed: its rows keep a sync to edit"
    assert kept.frequency == "once" and kept.next_run_at is None
    assert count == 3


async def test_a_once_sync_is_never_deleted_keeping_its_rows() -> None:
    async with _database() as db:
        _org, admin, sync_id = await _setup(db.sessions, frequency="once")
        async with db.sessions() as session:
            with pytest.raises(HTTPException) as refused:
                await api.delete_organization_sync(sync_id, rows="leave", db=session, admin=admin)
    assert refused.value.status_code == 422


async def test_a_purge_deletes_the_sync_rows_in_the_records_and_keeps_a_person_rows() -> None:
    async with _database() as db:
        org, admin, sync_id = await _setup(db.sessions, frequency="once", rows=5)
        async with db.sessions() as session:
            before = await _count(session, org, "defender")
            await api.delete_organization_sync(sync_id, rows="purge", db=session, admin=admin)
        async with db.sessions() as session:
            after = await _count(session, org, "defender")
            typed = await _count(session, org, "manual")
            gone = await session.get(OrganizationContextSync, sync_id)
    assert (before, after) == (5, 0)
    assert typed == 1
    assert gone is None


async def test_deleting_a_failed_once_sync_drops_its_import_so_no_row_stays_listed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#5919: a Once sync whose import failed (0 rows) is deleted: its import of the last day leaves the list too."""
    from app.services.inventory import import_jobs as jobs
    from tests.test_organization_import_jobs_5216 import FakeRedis

    redis = FakeRedis()

    async def fake_redis() -> FakeRedis:
        return redis

    async def fake_dispatch(job: dict[str, Any]) -> None:
        return None

    monkeypatch.setattr(jobs, "_redis", fake_redis)
    monkeypatch.setattr(jobs, "_dispatch", fake_dispatch)
    async with _database() as db:
        _org, admin, sync_id = await _setup(db.sessions, frequency="once", rows=0)
        job, _ = await jobs.start(admin, section="assets", source="defender", filters={}, sync_id=str(sync_id))
        await jobs._write(redis, {**job, "state": jobs.FAILED, "error": "HTTP 403", "ended_at": jobs._now()})
        await redis.delete(jobs._lock_key("assets", "defender"))
        assert [j["source"] for j in await jobs.list_jobs()] == ["defender"]
        async with db.sessions() as session:
            await api.delete_organization_sync(sync_id, rows="purge", db=session, admin=admin)
        async with db.sessions() as session:
            gone = await session.get(OrganizationContextSync, sync_id)
    assert gone is None
    assert await jobs.list_jobs() == [], "no import of the deleted sync is listed: the table draws no row for it"


async def test_a_purge_takes_the_rows_of_its_source_no_sync_stamped() -> None:
    """Rows imported before the stamp count as the sync's (``plan_rows``), in the records too."""
    async with _database() as db:
        org, admin, sync_id = await _setup(db.sessions, frequency="once", rows=4, sync_stamp=False)
        async with db.sessions() as session:
            await api.delete_organization_sync(sync_id, rows="purge", db=session, admin=admin)
        async with db.sessions() as session:
            after = await _count(session, org, "defender")
    assert after == 0


async def test_purging_a_source_no_sync_feeds_past_the_profile_cap_removes_every_row() -> None:
    """The orphan-source delete (``POST /sources/{source}/rows``) on a profile past the 5,000-asset cap.

    ctem.one, 14 Dec 2026: "Purge 416 rows" answered, the dialog closed and the row stayed. The source's
    rows go in the records, whatever their stamp (empty or a sync that no longer exists).
    """
    async with _database() as db:
        async with db.sessions() as session:
            admin = User(
                id=uuid.uuid4(), email=f"admin-{uuid.uuid4().hex[:8]}@test.local", full_name="A", hashed_password="x"
            )
            org = Organization(id=uuid.uuid4(), name="A", role="primary", relationship=None)
            session.add_all([admin, org])
            await session.flush()
            dead = str(uuid.uuid4())
            defender = [{**_host(i, sync_id=dead if i % 2 else ""), "name": f"z-{i:03d}"} for i in range(416)]
            session.add(
                OrganizationProfileRecord(
                    organization_id=org.id, revision=1, profile={"assets_exposure": defender}, source="api"
                )
            )
            await session.flush()
            assert await records.ensure_records(session, org.id) == org.id
            # 5,000 records of another source sort first, so the capped profile holds no Defender row.
            session.add_all(
                [
                    OrganizationAssetRecord(
                        organization_id=org.id,
                        source="tenable",
                        external_id=f"t-{i}",
                        name=f"a-{i:05d}",
                        name_key=f"a-{i:05d}",
                        category="host",
                        fields={"name": f"a-{i:05d}", "category": "host"},
                    )
                    for i in range(5000)
                ]
            )
            await session.commit()
            org_id = org.id
        async with db.sessions() as session:
            preview = await api.preview_organization_source_rows("defender", db=session, admin=admin)
            outcome = await api.apply_organization_source_rows(
                "defender", api.SourceRowsRequest(), db=session, admin=admin
            )
        async with db.sessions() as session:
            after = await _count(session, org_id, "defender")
            kept = await _count(session, org_id, "tenable")
    assert preview.counts.get("assets_exposure") == 416
    assert outcome.counts.get("assets_exposure") == 416
    assert (after, kept) == (0, 5000)


async def test_a_purge_that_leaves_rows_answers_an_error_never_a_success(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fewer rows removed than announced is a 409, the rows and the sync kept (never 200/204 with the row left)."""

    async def _removes_nothing(*_args: Any, **_kwargs: Any) -> list[uuid.UUID]:
        return []

    async with _database() as db:
        org, admin, sync_id = await _setup(db.sessions, frequency="once", rows=4)
        monkeypatch.setattr(records, "remove_rows", _removes_nothing)
        async with db.sessions() as session:
            with pytest.raises(HTTPException) as short_sync:
                await api.delete_organization_sync(sync_id, rows="purge", db=session, admin=admin)
        async with db.sessions() as session:
            with pytest.raises(HTTPException) as short_source:
                await api.apply_organization_source_rows("defender", api.SourceRowsRequest(), db=session, admin=admin)
        async with db.sessions() as session:
            left = await _count(session, org, "defender")
            still = await session.get(OrganizationContextSync, sync_id)
    assert short_sync.value.status_code == 409 and short_source.value.status_code == 409
    assert "left 4 of 4 rows" in str(short_sync.value.detail)
    assert left == 4 and still is not None


async def _run_revision(engine: Any, revision: Any) -> None:
    """Run the upgrade as ``env.py`` does: the migration context owns the transaction, which the
    revision's ``autocommit_block`` commits and reopens."""

    def _call(sync_conn: Any) -> None:
        context = MigrationContext.configure(sync_conn)
        with Operations.context(context), context.begin_transaction():
            revision.upgrade()

    async with engine.connect() as conn:
        await conn.run_sync(_call)


async def _stamps(session: AsyncSession, org: uuid.UUID) -> set[str]:
    rec = OrganizationAssetRecord
    rows = await session.execute(select(rec.sync_id).where(rec.organization_id == org, rec.source == "defender"))
    return {str(stamp) for stamp in rows.scalars()}


async def _orphan(db: Any, *, rows: int) -> tuple[uuid.UUID, User]:
    """*rows* Defender hosts whose sync was deleted before #5395 with "keep the rows"."""
    org, admin, sync_id = await _setup(db.sessions, frequency="daily", rows=rows)
    async with db.sessions() as session:
        await session.delete(await session.get(OrganizationContextSync, sync_id))
        await session.commit()
    return org, admin


async def test_a_once_sync_the_migration_adopted_is_deleted_with_its_rows() -> None:
    """After ``w5395orphsync01`` adopts the rows, delete with purge of that Once sync clears the source."""
    revision = _load_revision()
    async with _database() as db:
        org, admin = await _orphan(db, rows=6)
        await _run_revision(db.engine, revision)
        async with db.sessions() as session:
            adopted = (await session.execute(select(OrganizationContextSync))).scalars().one()
            await api.delete_organization_sync(adopted.id, rows="purge", db=session, admin=admin)
        async with db.sessions() as session:
            after = await _count(session, org, "defender")
            listed = await api.list_organization_sources(db=session, _reader=admin)
            syncs = list((await session.execute(select(OrganizationContextSync))).scalars())
    assert after == 0 and syncs == []
    assert "defender" not in {s.key for s in listed}


def _load_revision() -> Any:
    spec = importlib.util.spec_from_file_location("w5395orphsync01", _REVISION)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


async def test_the_migration_gives_rows_without_a_live_sync_a_once_sync_and_stamps_them() -> None:
    revision = _load_revision()
    async with _database() as db:
        org, _admin = await _orphan(db, rows=3)
        await _run_revision(db.engine, revision)
        await _run_revision(db.engine, revision)  # idempotent: nothing left to adopt
        async with db.sessions() as session:
            syncs = list((await session.execute(select(OrganizationContextSync))).scalars())
            stamps = await _stamps(session, org)
    assert len(syncs) == 1
    adopted = syncs[0]
    assert (adopted.section, adopted.source, adopted.frequency, adopted.direction) == (
        "assets",
        "defender",
        "once",
        "inbound",
    )
    assert adopted.remove_gone is False, "a first save or Run now never deletes the rows it was given"
    assert adopted.enabled is False
    assert stamps == {str(adopted.id)}


async def test_a_live_sync_that_removes_gone_rows_never_adopts_the_orphans() -> None:
    """A live Daily sync with ``remove_gone`` would delete the adopted rows outside its read: a Once sync takes them."""
    revision = _load_revision()
    async with _database() as db:
        org, _admin = await _orphan(db, rows=3)
        async with db.sessions() as session:
            live = OrganizationContextSync(
                id=uuid.uuid4(),
                section="assets",
                source="defender",
                direction="inbound",
                frequency="daily",
                remove_gone=True,
            )
            session.add(live)
            await session.commit()
            live_id = live.id
        await _run_revision(db.engine, revision)
        async with db.sessions() as session:
            syncs = {s.id: s for s in (await session.execute(select(OrganizationContextSync))).scalars()}
            stamps = await _stamps(session, org)
    assert len(syncs) == 2
    created = next(s for i, s in syncs.items() if i != live_id)
    assert (created.frequency, created.remove_gone) == ("once", False)
    assert stamps == {str(created.id)}, "the live sync that removes gone rows holds none of them"


async def test_a_live_sync_that_keeps_gone_rows_adopts_the_orphans() -> None:
    revision = _load_revision()
    async with _database() as db:
        org, _admin = await _orphan(db, rows=3)
        async with db.sessions() as session:
            live = OrganizationContextSync(
                id=uuid.uuid4(),
                section="assets",
                source="defender",
                direction="inbound",
                frequency="daily",
                remove_gone=False,
            )
            session.add(live)
            await session.commit()
            live_id = live.id
        await _run_revision(db.engine, revision)
        async with db.sessions() as session:
            syncs = list((await session.execute(select(OrganizationContextSync))).scalars())
            stamps = await _stamps(session, org)
    assert [s.id for s in syncs] == [live_id], "no Once sync created"
    assert stamps == {str(live_id)}


async def test_the_migration_stamps_the_rows_in_batches() -> None:
    """``backend/AGENTS.md`` rule 4: bounded batches, each committed on its own, until none is left."""
    revision = _load_revision()
    async with _database() as db:
        org, _admin = await _orphan(db, rows=7)
        autocommit = db.engine.execution_options(isolation_level="AUTOCOMMIT")
        async with autocommit.connect() as conn:
            stamped = await conn.run_sync(lambda sync_conn: revision.adopt_orphan_rows(sync_conn, batch_size=2))
        async with db.sessions() as session:
            syncs = list((await session.execute(select(OrganizationContextSync))).scalars())
            stamps = await _stamps(session, org)
    assert stamped == {"assets:defender": 7}
    assert len(syncs) == 1 and stamps == {str(syncs[0].id)}
