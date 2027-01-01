"""The retention sweep purges one workset at a time, on a real PostgreSQL (#7006).

It used to purge its whole batch in one transaction: one workset that could not
be deleted undid the purges before it, stopped the ones after it, and the next
hour started again on the same one.
"""

from __future__ import annotations

import importlib.util
import logging
import uuid
from collections.abc import Awaitable, Callable
from contextlib import AbstractAsyncContextManager
from datetime import UTC, datetime, timedelta, tzinfo
from pathlib import Path
from typing import Any

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import Connection, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

import app.models  # noqa: F401 - registers every mapper
from app.models.user import User
from app.models.workset import Workset, WorksetItem
from app.services import workset as workset_service
from app.services.workset import sweep_worksets
from tests.scratch_database import ALL_TABLES, ScratchDatabase, scratch_database

pytestmark = pytest.mark.integration

_FIRST, _SECOND, _THIRD = (uuid.UUID(int=n) for n in (1, 2, 3))
_WEEK = timedelta(days=7)
_REVISION = Path(__file__).resolve().parents[1] / "alembic/versions/w7006refidx1_index_workset_item_references.py"


def _database() -> AbstractAsyncContextManager[ScratchDatabase]:
    return scratch_database("wssweep", tables=ALL_TABLES, extensions=("vector",))


async def _seed(factory: async_sessionmaker[AsyncSession], *ids: uuid.UUID, resolved: bool = False) -> None:
    """One due workset of one item per id: expired an hour ago, or resolved a month ago."""
    now = datetime.now(UTC)
    async with factory() as session:
        user = User(id=uuid.uuid4(), email="sweep@test.local", full_name="Sweep", hashed_password="x")
        session.add(user)
        await session.flush()
        for workset_id in ids:
            session.add(
                Workset(
                    id=workset_id,
                    user_id=user.id,
                    key=f"due-{workset_id.int}",
                    scope="global",
                    status="resolved" if resolved else "active",
                    resolved_at=now - timedelta(days=30) if resolved else None,
                    expires_at=None if resolved else now - timedelta(hours=1),
                )
            )
            await session.flush()
            session.add(_item(workset_id, created_at=now - timedelta(days=31)))
        await session.commit()


def _item(workset_id: uuid.UUID, *, created_at: datetime) -> WorksetItem:
    return WorksetItem(id=uuid.uuid4(), workset_id=workset_id, title="R", created_at=created_at)


async def _left(factory: async_sessionmaker[AsyncSession]) -> list[uuid.UUID]:
    async with factory() as session:
        return list((await session.execute(select(Workset.id).order_by(Workset.id))).scalars())


def _before_each_purge(monkeypatch: pytest.MonkeyPatch, act: Callable[[uuid.UUID], Awaitable[None]]) -> None:
    """Run *act* once the sweep has listed the due worksets, before it takes the lock of each."""
    real = workset_service._purge_if_due

    async def _acted(workset_id: uuid.UUID, due: Any, now: datetime) -> str | None:
        await act(workset_id)
        return await real(workset_id, due, now)

    monkeypatch.setattr(workset_service, "_purge_if_due", _acted)


@pytest.mark.parametrize("failing", [_FIRST, _SECOND, _THIRD], ids=["first", "second", "third"])
async def test_a_purge_that_fails_neither_undoes_nor_stops_the_others(
    caplog: pytest.LogCaptureFixture, failing: uuid.UUID
) -> None:
    """The database refuses one delete, as a statement timeout does, wherever it falls in the pass."""
    async with _database() as db:
        await _seed(db.sessions, _FIRST, _SECOND, _THIRD)
        async with db.engine.begin() as conn:
            await conn.execute(
                text(
                    "CREATE FUNCTION refuse() RETURNS trigger LANGUAGE plpgsql AS "
                    "$$ BEGIN RAISE EXCEPTION 'canceling statement due to statement timeout' "
                    "USING ERRCODE = '57014'; END $$"
                )
            )
            await conn.execute(
                text(
                    "CREATE TRIGGER refuse BEFORE DELETE ON worksets FOR EACH ROW "
                    f"WHEN (OLD.id = '{failing}') EXECUTE FUNCTION refuse()"
                )
            )

        with caplog.at_level(logging.ERROR, logger=workset_service.__name__):
            assert await sweep_worksets(resolved_after=_WEEK) == {"resolved": 0, "expired": 2}

        assert await _left(db.sessions) == [failing]
        async with db.sessions() as session:
            # Its own purge is undone whole: the items are still there.
            assert (await session.execute(select(WorksetItem.workset_id))).scalars().all() == [failing]
        assert [str(failing) in record.getMessage() for record in caplog.records] == [True]
        assert "statement timeout" in caplog.text


async def test_a_workset_renewed_since_it_was_listed_is_kept(monkeypatch: pytest.MonkeyPatch) -> None:
    async with _database() as db:
        await _seed(db.sessions, _FIRST, _SECOND)

        async def _renew(workset_id: uuid.UUID) -> None:
            if workset_id == _FIRST:
                async with db.sessions() as session:
                    await session.execute(
                        update(Workset)
                        .where(Workset.id == workset_id)
                        .values(expires_at=datetime.now(UTC) + timedelta(days=1))
                    )
                    await session.commit()

        _before_each_purge(monkeypatch, _renew)

        assert await sweep_worksets(resolved_after=_WEEK) == {"resolved": 0, "expired": 1}
        assert await _left(db.sessions) == [_FIRST]


async def test_a_resolved_workset_that_took_an_item_since_it_was_listed_is_kept(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _database() as db:
        await _seed(db.sessions, _FIRST, _SECOND, resolved=True)

        async def _write(workset_id: uuid.UUID) -> None:
            if workset_id == _FIRST:
                async with db.sessions() as session:
                    session.add(_item(workset_id, created_at=datetime.now(UTC)))
                    await session.commit()

        _before_each_purge(monkeypatch, _write)

        assert await sweep_worksets(resolved_after=_WEEK) == {"resolved": 1, "expired": 0}
        assert await _left(db.sessions) == [_FIRST]


async def test_a_workset_held_by_a_writer_is_left_for_the_next_pass() -> None:
    async with _database() as db:
        await _seed(db.sessions, _FIRST, _SECOND)
        async with db.sessions() as writer:
            await writer.execute(select(Workset.id).where(Workset.id == _FIRST).with_for_update())

            assert await sweep_worksets(resolved_after=_WEEK) == {"resolved": 0, "expired": 1}
            assert await _left(db.sessions) == [_FIRST]
            await writer.rollback()

        assert await sweep_worksets(resolved_after=_WEEK) == {"resolved": 0, "expired": 1}
        assert await _left(db.sessions) == []


async def test_a_pass_out_of_time_leaves_the_rest_to_the_next_one(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(workset_service, "SWEEP_BUDGET_SECONDS", 0.0)
    async with _database() as db:
        await _seed(db.sessions, _FIRST, _SECOND, _THIRD)
        for left in (2, 1, 0):
            assert await sweep_worksets(resolved_after=_WEEK) == {"resolved": 0, "expired": 1}
            assert len(await _left(db.sessions)) == left


async def test_a_slow_failure_does_not_keep_the_others_from_being_reached(monkeypatch: pytest.MonkeyPatch) -> None:
    """One failing purge can use a whole pass: another hour starts on another workset."""
    monkeypatch.setattr(workset_service, "SWEEP_BUDGET_SECONDS", 0.0)
    tried: list[uuid.UUID] = []

    async def _fails(workset_id: uuid.UUID, _due: Any, _now: datetime) -> str | None:
        tried.append(workset_id)
        raise RuntimeError("canceling statement due to statement timeout")

    monkeypatch.setattr(workset_service, "_purge_if_due", _fails)
    # The worksets are seeded from the real date: a fixed hour would stop finding them due once past.
    hour = datetime.now(UTC)

    class _Clock(datetime):
        @classmethod
        def now(cls, tz: tzinfo | None = None) -> Any:
            return hour

    async with _database() as db:
        await _seed(db.sessions, _FIRST, _SECOND, _THIRD)
        monkeypatch.setattr(workset_service, "datetime", _Clock)
        for _ in range(3):
            assert await sweep_worksets(resolved_after=_WEEK) == {"resolved": 0, "expired": 0}
            hour += timedelta(hours=1)

    assert sorted(tried) == [_FIRST, _SECOND, _THIRD]


async def test_the_migration_builds_the_indexes_the_model_declares() -> None:
    spec = importlib.util.spec_from_file_location(_REVISION.stem, _REVISION)
    assert spec is not None and spec.loader is not None
    revision = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(revision)
    names = {name for name, _definition in revision._INDEXES}

    async def _run(db: ScratchDatabase, step: Callable[[], None]) -> dict[str, str]:
        def _call(conn: Connection) -> None:
            context = MigrationContext.configure(conn)
            with Operations.context(context), context.begin_transaction():
                step()

        async with db.engine.connect() as conn:
            await conn.run_sync(_call)
            await conn.commit()
            rows = await conn.execute(
                text("SELECT indexname, indexdef FROM pg_indexes WHERE tablename = 'workset_items'")
            )
            return {row.indexname: row.indexdef for row in rows if row.indexname in names}

    async with _database() as db:
        # The database is built from the model.
        declared = await _run(db, lambda: None)
        assert set(declared) == names
        assert await _run(db, revision.downgrade) == {}
        assert await _run(db, revision.upgrade) == declared
        # Run again: a replica that crashed after the build.
        assert await _run(db, revision.upgrade) == declared
