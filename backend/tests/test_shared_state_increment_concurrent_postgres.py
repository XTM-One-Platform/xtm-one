"""Concurrent ``increment_json`` writes on one shared-state counter (#4763).

Two runs add to the same counter at once, each in its own database session.
The row lock serialises them, so both increments land: a = 10 becomes 12,
never 11. Runs against PostgreSQL.
"""

from __future__ import annotations

import asyncio
import os
import urllib.parse
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError, OperationalError, ProgrammingError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import app.models  # noqa: F401 - registers every mapper
from app.core.database import Base
from app.models.shared_state import SharedState
from app.models.user import User
from app.services.company_managed_writes import agent_writer

pytestmark = pytest.mark.integration

_AGENT = agent_writer(is_company_managed=False)


def _base_url() -> str:
    return os.environ.get(
        "DATABASE_URL",
        "postgresql+asyncpg://copilot:copilot@localhost:5432/copilot",
    )


@asynccontextmanager
async def _temp_database() -> AsyncIterator[async_sessionmaker]:
    parsed = urllib.parse.urlparse(_base_url())
    admin_url = parsed._replace(path="/postgres").geturl()
    db_name = f"ssincr_{uuid.uuid4().hex[:10]}"
    test_url = parsed._replace(path=f"/{db_name}").geturl()
    admin_engine = create_async_engine(admin_url, isolation_level="AUTOCOMMIT")
    try:
        async with admin_engine.connect() as conn:
            await conn.execute(text(f'CREATE DATABASE "{db_name}"'))
    except (DBAPIError, OperationalError, ProgrammingError) as exc:
        orig = getattr(exc, "orig", None)
        if (getattr(orig, "pgcode", None) or getattr(orig, "sqlstate", None)) == "42501":
            pytest.skip("DATABASE_URL user requires CREATEDB privilege")
        raise
    except Exception as exc:  # pragma: no cover - no PG in this environment
        pytest.skip(f"Cannot connect to PostgreSQL: {exc}")
    finally:
        await admin_engine.dispose()
    engine = create_async_engine(test_url, pool_size=20, max_overflow=10)
    try:
        async with engine.begin() as conn:
            await conn.execute(text("CREATE EXTENSION IF NOT EXISTS vector"))
            await conn.run_sync(Base.metadata.create_all)
        yield async_sessionmaker(engine, expire_on_commit=False)
    finally:
        await engine.dispose()
        cleanup = create_async_engine(admin_url, isolation_level="AUTOCOMMIT")
        try:
            async with cleanup.connect() as conn:
                await conn.execute(
                    text(
                        "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                        "WHERE datname = :db AND pid <> pg_backend_pid()"
                    ),
                    {"db": db_name},
                )
                await conn.execute(text(f'DROP DATABASE IF EXISTS "{db_name}"'))
        finally:
            await cleanup.dispose()


@asynccontextmanager
async def _pointed_at(sessions) -> AsyncIterator[None]:
    """Point the service's own sessions at the scratch database."""
    from app.core import database as db_module

    original = db_module.async_session
    db_module.async_session = sessions
    try:
        yield
    finally:
        db_module.async_session = original


async def _user(sessions) -> str:
    async with sessions() as session:
        user = User(
            id=uuid.uuid4(), email="counters@example.com", full_name="counters", hashed_password="x", role="user"
        )
        session.add(user)
        await session.commit()
        return str(user.id)


async def _stored(sessions, key: str) -> dict:
    async with sessions() as session:
        row = (await session.execute(select(SharedState).where(SharedState.key == key))).scalars().one()
        return dict(row.value or {})


@pytest.mark.asyncio
async def test_two_concurrent_increments_both_land() -> None:
    from app.services.shared_state import upsert_state

    async with _temp_database() as sessions, _pointed_at(sessions):
        uid = await _user(sessions)
        await upsert_state(user_id=uid, key="desk", value={"counters": {"a": 10}}, writer=_AGENT)

        async def _one() -> dict:
            return await upsert_state(user_id=uid, key="desk", increment={"counters.a": 1}, writer=_AGENT)

        answers = await asyncio.gather(_one(), _one())

        assert (await _stored(sessions, "desk"))["counters"]["a"] == 12
        assert sorted(answer["incremented"]["counters.a"] for answer in answers) == [11, 12]


@pytest.mark.asyncio
async def test_ten_concurrent_tool_increments_all_land() -> None:
    """The same race through set_shared_state, its parsing and answer paths included."""
    from types import SimpleNamespace

    from app.services.builtin_tools import build_shared_state_tools
    from app.tools.base import ToolCall

    async with _temp_database() as sessions, _pointed_at(sessions):
        uid = await _user(sessions)
        _, executor = build_shared_state_tools(SimpleNamespace(), uid, "")

        async def _one():
            return await executor.execute_tool(
                ToolCall(
                    id=str(uuid.uuid4()),
                    name="set_shared_state",
                    arguments={"key": "desk", "increment_json": '{"counters.filed": 1, "counters.detections": 3}'},
                )
            )

        results = await asyncio.gather(*(_one() for _ in range(10)))
        for result in results:
            assert not result.is_error, result.content
            assert "incremented, now" in result.content, result.content
        assert (await _stored(sessions, "desk"))["counters"] == {"filed": 10, "detections": 30}
