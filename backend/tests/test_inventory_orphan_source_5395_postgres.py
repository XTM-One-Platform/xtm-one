"""#5395 on PostgreSQL: a platform's rows always have a sync, and a purge removes them.

- Deleting a repeating inbound sync with "keep the rows" stops it as a Once sync: still listed,
  its rows and stamp kept, editable (no dead-end source with Delete as its only action).
- A Once sync kept with its rows is refused (422): it is deleted with them.
- A purge deletes the rows in the asset records (count before / after), the source's other
  syncs' rows and a person's rows kept.
- The ``w5395orphsync01`` migration gives the rows no live sync stamped a Once sync.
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

_REVISION = Path(__file__).resolve().parents[1] / "alembic" / "versions" / (
    "w5395orphsync01_adopt_rows_without_a_live_sync.py"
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


async def test_a_purge_takes_the_rows_of_its_source_no_sync_stamped() -> None:
    """Rows imported before the stamp count as the sync's (``plan_rows``), in the records too."""
    async with _database() as db:
        org, admin, sync_id = await _setup(db.sessions, frequency="once", rows=4, sync_stamp=False)
        async with db.sessions() as session:
            await api.delete_organization_sync(sync_id, rows="purge", db=session, admin=admin)
        async with db.sessions() as session:
            after = await _count(session, org, "defender")
    assert after == 0


def _load_revision() -> Any:
    spec = importlib.util.spec_from_file_location("w5395orphsync01", _REVISION)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


async def test_the_migration_gives_rows_without_a_live_sync_a_once_sync_and_stamps_them() -> None:
    revision = _load_revision()
    async with _database() as db:
        org, _admin, sync_id = await _setup(db.sessions, frequency="daily", rows=3)
        async with db.sessions() as session:
            # The sync that wrote them is gone (deleted before #5395 with "keep the rows").
            gone = await session.get(OrganizationContextSync, sync_id)
            await session.delete(gone)
            await session.commit()

        def _run(sync_conn: Any) -> None:
            with Operations.context(MigrationContext.configure(sync_conn)):
                revision.upgrade()

        async with db.engine.begin() as conn:
            await conn.run_sync(_run)
        async with db.engine.begin() as conn:
            await conn.run_sync(_run)  # idempotent: nothing left to adopt
        async with db.sessions() as session:
            syncs = list((await session.execute(select(OrganizationContextSync))).scalars())
            stamps = {
                r.sync_id
                for r in (
                    await session.execute(
                        select(OrganizationAssetRecord).where(
                            OrganizationAssetRecord.organization_id == org,
                            OrganizationAssetRecord.source == "defender",
                        )
                    )
                ).scalars()
            }
    assert len(syncs) == 1
    adopted = syncs[0]
    assert (adopted.section, adopted.source, adopted.frequency, adopted.direction) == (
        "assets",
        "defender",
        "once",
        "inbound",
    )
    assert stamps == {str(adopted.id)}
