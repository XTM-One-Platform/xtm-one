# SPDX-License-Identifier: Apache-2.0
"""#6831 on PostgreSQL: a time limit never interrupts a statement, so the session stays usable."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable, Coroutine
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from app.core.db_limit import limited
from tests.scratch_database import scratch_database

pytestmark = pytest.mark.integration

Work = Callable[[Any], Coroutine[Any, Any, None]]


async def _in_a_statement(db: Any) -> None:
    await db.execute(text("SELECT pg_sleep(0.6)"))
    await db.execute(text("INSERT INTO kept VALUES (2)"))


async def _between_statements(db: Any) -> None:
    for _ in range(1000):
        await db.execute(text("INSERT INTO kept VALUES (2)"))
        await db.execute(text("SELECT pg_sleep(0.02)"))


async def _after_the_last_statement(db: Any) -> None:
    await db.execute(text("INSERT INTO kept SELECT 2 FROM pg_sleep(0.6)"))
    await asyncio.sleep(60)


async def _in_a_savepoint_of_its_own(db: Any) -> None:
    async with db.begin_nested():
        await _in_a_statement(db)


async def _before_a_savepoint(db: Any) -> None:
    await db.execute(text("SELECT pg_sleep(0.6)"))
    async with db.begin_nested():
        await db.execute(text("INSERT INTO kept VALUES (2)"))


async def _before_the_release_of_a_savepoint(db: Any) -> None:
    async with db.begin_nested():
        await db.execute(text("INSERT INTO kept SELECT 2 FROM pg_sleep(0.6)"))
    await db.execute(text("INSERT INTO kept VALUES (2)"))


async def _after_a_failed_statement(db: Any) -> None:
    with pytest.raises(DBAPIError):
        async with db.begin_nested():
            await db.execute(text("SELECT 1 / 0 FROM pg_sleep(0.6)"))
    await asyncio.sleep(60)


@pytest.mark.parametrize(
    "work",
    [
        _in_a_statement,
        _between_statements,
        _after_the_last_statement,
        _in_a_savepoint_of_its_own,
        _before_a_savepoint,
        _before_the_release_of_a_savepoint,
        _after_a_failed_statement,
    ],
)
async def test_a_cut_rolls_back_to_the_savepoint_and_the_session_goes_on(work: Work) -> None:
    async with scratch_database("dblimit", tables=[]) as scratch, scratch.sessions() as db:
        await db.execute(text("CREATE TABLE kept (n int)"))
        await db.execute(text("INSERT INTO kept VALUES (1)"))
        backend = await db.scalar(text("SELECT pg_backend_pid()"))
        started = time.monotonic()
        with pytest.raises(TimeoutError):
            async with db.begin_nested():
                await limited(lambda: work(db), 0.2)
        assert time.monotonic() - started < 20
        await db.execute(text("INSERT INTO kept VALUES (3)"))
        assert await db.scalar(text("SELECT pg_backend_pid()")) == backend
        await db.commit()
        assert list((await db.execute(text("SELECT n FROM kept ORDER BY n"))).scalars()) == [1, 3]


async def test_a_statement_that_ends_the_work_past_the_limit_is_kept() -> None:
    async with scratch_database("dblimit", tables=[]) as scratch, scratch.sessions() as db:
        assert await limited(lambda: db.scalar(text("SELECT 7 FROM pg_sleep(0.5)")), 0.1) == 7


async def test_a_task_the_work_started_outlives_its_limit() -> None:
    async with scratch_database("dblimit", tables=[]) as scratch:
        started: list[asyncio.Task[Any]] = []

        async def _shared() -> Any:
            await asyncio.sleep(0.4)
            async with scratch.sessions() as other:
                return await other.scalar(text("SELECT 7"))

        async def _work() -> None:
            started.append(asyncio.create_task(_shared()))
            await asyncio.sleep(60)

        with pytest.raises(TimeoutError):
            await limited(_work, 0.1)
        assert await started[0] == 7
