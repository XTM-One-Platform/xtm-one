"""The retention sweep purges one workset at a time, on a real PostgreSQL (#7006).

It used to purge its whole batch in one transaction: one workset that could not
be deleted undid the purges before it, stopped the ones after it, and the next
hour started again on the same one.
"""

from __future__ import annotations

import logging
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select, text, update
from sqlalchemy.ext.asyncio import async_sessionmaker

import app.models  # noqa: F401 - registers every mapper
from app.models.user import User
from app.models.workset import Workset, WorksetItem
from app.services import workset as workset_service
from app.services.workset import sweep_worksets
from tests.scratch_database import ALL_TABLES, scratch_database

pytestmark = pytest.mark.integration

_FIRST, _SECOND, _THIRD = (uuid.UUID(int=n) for n in (1, 2, 3))
_WEEK = timedelta(days=7)


def _database():
    return scratch_database("wssweep", tables=ALL_TABLES, extensions=("vector",))


async def _seed(factory: async_sessionmaker, *ids: uuid.UUID, resolved: bool = False) -> None:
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


async def _left(factory: async_sessionmaker) -> list[uuid.UUID]:
    async with factory() as session:
        return list((await session.execute(select(Workset.id).order_by(Workset.id))).scalars())


def _before_each_purge(monkeypatch, act) -> None:
    """Run *act* once the sweep has listed the due worksets, before it takes the lock of each."""
    real = workset_service._purge_if_due

    async def _acted(workset_id, due, now):
        await act(workset_id)
        return await real(workset_id, due, now)

    monkeypatch.setattr(workset_service, "_purge_if_due", _acted)


@pytest.mark.parametrize("failing", [_FIRST, _SECOND, _THIRD], ids=["first", "second", "third"])
async def test_a_purge_that_fails_neither_undoes_nor_stops_the_others(monkeypatch, caplog, failing):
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


async def test_a_workset_renewed_since_it_was_listed_is_kept(monkeypatch):
    async with _database() as db:
        await _seed(db.sessions, _FIRST, _SECOND)

        async def _renew(workset_id):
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


async def test_a_resolved_workset_that_took_an_item_since_it_was_listed_is_kept(monkeypatch):
    async with _database() as db:
        await _seed(db.sessions, _FIRST, _SECOND, resolved=True)

        async def _write(workset_id):
            if workset_id == _FIRST:
                async with db.sessions() as session:
                    session.add(_item(workset_id, created_at=datetime.now(UTC)))
                    await session.commit()

        _before_each_purge(monkeypatch, _write)

        assert await sweep_worksets(resolved_after=_WEEK) == {"resolved": 1, "expired": 0}
        assert await _left(db.sessions) == [_FIRST]


async def test_a_workset_held_by_a_writer_is_left_for_the_next_pass():
    async with _database() as db:
        await _seed(db.sessions, _FIRST, _SECOND)
        async with db.sessions() as writer:
            await writer.execute(select(Workset.id).where(Workset.id == _FIRST).with_for_update())

            assert await sweep_worksets(resolved_after=_WEEK) == {"resolved": 0, "expired": 1}
            assert await _left(db.sessions) == [_FIRST]
            await writer.rollback()

        assert await sweep_worksets(resolved_after=_WEEK) == {"resolved": 0, "expired": 1}
        assert await _left(db.sessions) == []


async def test_a_pass_out_of_time_leaves_the_rest_to_the_next_one(monkeypatch):
    monkeypatch.setattr(workset_service, "SWEEP_BUDGET_SECONDS", 0.0)
    async with _database() as db:
        await _seed(db.sessions, _FIRST, _SECOND, _THIRD)
        for left in (2, 1, 0):
            assert await sweep_worksets(resolved_after=_WEEK) == {"resolved": 0, "expired": 1}
            assert len(await _left(db.sessions)) == left


async def test_a_slow_failure_does_not_keep_the_others_from_being_reached(monkeypatch):
    """One failing purge can use a whole pass: another hour starts on another workset."""
    monkeypatch.setattr(workset_service, "SWEEP_BUDGET_SECONDS", 0.0)
    tried: list[uuid.UUID] = []

    async def _fails(workset_id, _due, _now):
        tried.append(workset_id)
        raise RuntimeError("canceling statement due to statement timeout")

    monkeypatch.setattr(workset_service, "_purge_if_due", _fails)
    hour = datetime(2027, 1, 1, tzinfo=UTC)

    class _Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return hour

    async with _database() as db:
        await _seed(db.sessions, _FIRST, _SECOND, _THIRD)
        monkeypatch.setattr(workset_service, "datetime", _Clock)
        for _ in range(3):
            assert await sweep_worksets(resolved_after=_WEEK) == {"resolved": 0, "expired": 0}
            hour += timedelta(hours=1)

    assert sorted(tried) == [_FIRST, _SECOND, _THIRD]
