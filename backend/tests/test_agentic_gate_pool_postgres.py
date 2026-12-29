"""The background gate never deadlocks the connection pool (#7308).

The gate reads the AI switch on the caller's session, which keeps its
connection, then the licence on a session of its own. On a cache miss as many
callers as the pool has connections each held one while they all waited for
the shared licence read, which waited for a connection: nothing moved until the
pool timeout. Run on a real pool, smaller than the burst.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker, create_async_engine

import app.models  # noqa: F401 - registers every mapper on Base.metadata
from app.api.v1 import platform as platform_api
from app.models.platform_settings import PlatformSettings
from app.models.user import User
from app.services import agentic_gate, ai_state, assignment_engine, workset_processing
from app.services.agentic_gate import AI_DISABLED_CODE, LICENSE_REQUIRED_CODE, AgenticVerdict
from tests.scratch_database import ALL_TABLES, app_sessions_bound_to, scratch_database

pytestmark = pytest.mark.integration

POOL = 3
BURST = POOL + 5
POOL_TIMEOUT = 5.0


@asynccontextmanager
async def _small_pool() -> AsyncIterator[tuple[AsyncEngine, async_sessionmaker]]:
    """A scratch database behind a pool of :data:`POOL` connections, the app's own sessions included."""
    async with scratch_database("gatepool", tables=ALL_TABLES, extensions=("vector",)) as db:
        engine = create_async_engine(db.url, pool_size=POOL, max_overflow=0, pool_timeout=POOL_TIMEOUT)
        try:
            with app_sessions_bound_to(engine):
                _forget()
                yield engine, async_sessionmaker(engine, expire_on_commit=False)
        finally:
            _forget()
            await engine.dispose()


def _forget() -> None:
    """Both halves of the gate cold, as at a worker's start."""
    ai_state.invalidate_cache()
    agentic_gate.invalidate_cache()


def _licence(monkeypatch, *, licensed: bool = True, broken: bool = False) -> None:
    """The licence half pinned, still read with a statement on the session it is given."""

    async def _read(db) -> bool:
        await db.execute(text("SELECT * FROM no_such_table" if broken else "SELECT 1"))
        return licensed

    monkeypatch.setattr(platform_api, "is_agentic_ai_licensed", _read)


async def _burst(ask) -> tuple[list, float]:
    started = time.monotonic()
    answers = await asyncio.gather(*(ask() for _ in range(BURST)))
    return answers, time.monotonic() - started


@pytest.mark.parametrize("mid_transaction", [False, True])
async def test_a_burst_larger_than_the_pool_is_answered_at_once(monkeypatch, mid_transaction):
    _licence(monkeypatch)
    async with _small_pool() as (_engine, sessions):

        async def _ask() -> AgenticVerdict:
            async with sessions() as db:
                if mid_transaction:
                    await db.execute(text("SELECT 1"))
                return await agentic_gate.agentic_verdict(db)

        answers, seconds = await _burst(_ask)

    assert answers == [AgenticVerdict(None)] * BURST
    assert seconds < POOL_TIMEOUT / 2


async def test_a_caller_holding_a_connection_never_waits_on_the_shared_read(monkeypatch):
    """The switch cached and the licence not: the callers hold their work's connection."""
    _licence(monkeypatch)
    async with _small_pool() as (_engine, sessions):
        everyone_holds = asyncio.Barrier(POOL)

        async def _ask() -> AgenticVerdict:
            async with sessions() as db:
                await db.execute(text("SELECT 1"))
                await everyone_holds.wait()
                ai_state.prime_cache(True)
                return await agentic_gate.agentic_verdict(db)

        started = time.monotonic()
        answers = await asyncio.gather(*(_ask() for _ in range(POOL)))

    assert answers == [AgenticVerdict(None)] * POOL
    assert time.monotonic() - started < POOL_TIMEOUT / 2


async def test_a_burst_whose_licence_read_fails_keeps_the_failure_policy(monkeypatch):
    _licence(monkeypatch, broken=True)
    async with _small_pool() as (_engine, sessions):
        monkeypatch.setattr(agentic_gate, "_last_known", None)

        async def _ask() -> tuple[AgenticVerdict, int]:
            async with sessions() as db:
                verdict = await agentic_gate.agentic_verdict(db)
                # The failed read is absorbed by its savepoint: the caller goes on.
                return verdict, await db.scalar(text("SELECT 1"))

        answers, seconds = await _burst(_ask)
        assert answers == [(AgenticVerdict(LICENSE_REQUIRED_CODE, transient=True), 1)] * BURST
        assert seconds < POOL_TIMEOUT / 2

        # Read once, then unreadable within the same edition: the last answer stands.
        _licence(monkeypatch)
        async with sessions() as db:
            assert await agentic_gate.agentic_refusal(db) is None
        monkeypatch.setattr(agentic_gate, "_cache", None)
        _licence(monkeypatch, broken=True)
        answers, _seconds = await _burst(_ask)
        assert answers == [(AgenticVerdict(None), 1)] * BURST


async def test_the_switch_is_still_answered_before_the_licence(monkeypatch):
    _licence(monkeypatch, licensed=False)
    async with _small_pool() as (_engine, sessions):
        async with sessions() as db:
            assert await agentic_gate.agentic_verdict(db) == AgenticVerdict(LICENSE_REQUIRED_CODE)
            db.add(PlatformSettings(ai_disabled=True))
            await db.commit()
        _forget()
        async with sessions() as db:
            assert await agentic_gate.agentic_verdict(db) == AgenticVerdict(AI_DISABLED_CODE)


async def test_the_read_leaves_the_callers_session_as_it_was(monkeypatch):
    """The real licence read: it loads (and may create) the settings row on a session of its own."""
    async with _small_pool() as (_engine, sessions):
        async with sessions() as db:
            await db.execute(text("SELECT 1"))
            pending = User(id=uuid.uuid4(), email="gate@example.com", full_name="g", hashed_password="x")
            db.add(pending)
            await agentic_gate.agentic_verdict(db)
            assert pending in db.new, "the caller's pending work is not flushed by the gate"
            assert not [row for row in db.identity_map.values() if isinstance(row, PlatformSettings)]
            await db.commit()
        async with sessions() as db:
            assert await db.scalar(select(User.id).where(User.email == "gate@example.com")) == pending.id
            assert (await db.execute(select(PlatformSettings))).first() is None, "a gate writes nothing"


async def test_a_burst_of_triggers_mid_transaction_takes_no_second_connection(monkeypatch):
    _licence(monkeypatch, licensed=False)
    assignment = SimpleNamespace(id=uuid.uuid4(), name="Triage", enabled=True)
    async with _small_pool() as (_engine, sessions):

        async def _trigger() -> str | None:
            async with sessions() as db:
                await db.execute(text("SELECT 1"))
                with pytest.raises(HTTPException) as caught:
                    await assignment_engine.trigger_assignment(assignment, SimpleNamespace(enabled=True), db=db)
                return agentic_gate.refusal_code(caught.value)

        answers, seconds = await _burst(_trigger)

    assert answers == [LICENSE_REQUIRED_CODE] * BURST
    assert seconds < POOL_TIMEOUT / 2


async def test_the_workset_passes_leave_connections_to_the_rest_of_the_process(monkeypatch):
    monkeypatch.setattr(workset_processing.settings, "db_pool_size", POOL)
    monkeypatch.setattr(workset_processing.settings, "db_max_overflow", 0)
    async with _small_pool() as (engine, sessions):
        release = asyncio.Event()
        ended = 0

        async def _transaction() -> None:
            nonlocal ended
            async with workset_processing._pass_session() as db:
                await db.execute(text("SELECT 1"))
                await release.wait()
            ended += 1

        passes = [asyncio.create_task(_transaction()) for _ in range(BURST * 4)]
        await asyncio.sleep(0.3)
        assert engine.pool.checkedout() == 1

        started = time.monotonic()
        async with sessions() as db:
            assert await db.scalar(text("SELECT 1")) == 1
        assert time.monotonic() - started < POOL_TIMEOUT / 2

        release.set()
        await asyncio.gather(*passes)
        assert ended == BURST * 4
