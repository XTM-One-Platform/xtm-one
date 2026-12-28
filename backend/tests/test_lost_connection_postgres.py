# SPDX-License-Identifier: Apache-2.0
"""A connection cut by a real PostgreSQL while a statement runs (#7032).

The retry of a workspace read and the answer of a tool both rest on SQLAlchemy
marking the connection invalidated: here the server ends the session for real.
"""

from __future__ import annotations

import asyncio
import uuid
from typing import Any

import pytest
from sqlalchemy import event, text
from sqlalchemy import exc as sa_exc

import app.models  # noqa: F401 - registers every table on Base.metadata
from app.core.db_availability import DATABASE_LOST_ANSWER, database_unavailable_reason, is_connection_lost
from app.core.failures import FailureKind
from app.models.chat import Conversation
from app.models.user import User
from app.services.sandbox_workspace.manifest import Limits, ManifestEntry
from app.services.sandbox_workspace.store import MemoryBlobs, WorkspaceScope, WorkspaceStore
from app.tools.base import CallableToolExecutor, ToolCall
from tests.scratch_database import ALL_TABLES, scratch_database

pytestmark = pytest.mark.integration

_FILES = "FROM sandbox_workspace_files"


async def _cut_while_sleeping(db: Any) -> sa_exc.DBAPIError:
    """The error of a statement whose session the server ends while it runs."""
    async with db.engine.connect() as work, db.engine.connect() as other:
        pid = (await work.execute(text("SELECT pg_backend_pid()"))).scalar()
        running = asyncio.create_task(work.execute(text("SELECT pg_sleep(30)")))
        active = text("SELECT count(*) FROM pg_stat_activity WHERE pid = :pid AND query LIKE '%pg_sleep%'")
        async with asyncio.timeout(20):
            while not (await other.execute(active, {"pid": pid})).scalar():
                await other.rollback()
                await asyncio.sleep(0.02)
        await other.execute(text("SELECT pg_terminate_backend(:pid, 5000)"), {"pid": pid})
        with pytest.raises(sa_exc.DBAPIError) as raised:
            await running
    return raised.value


async def test_a_session_ended_during_a_statement_is_a_lost_connection() -> None:
    async with scratch_database("lost_conn", tables=(), bind_app_sessions=False) as db:
        lost = await _cut_while_sleeping(db)
        async with db.engine.connect() as conn:
            with pytest.raises(sa_exc.DBAPIError) as refused:
                await conn.execute(text("SELECT no_such_column FROM pg_class"))

    assert "connection was closed in the middle of operation" in str(lost)
    assert is_connection_lost(lost)
    assert database_unavailable_reason(lost) == "database connection lost"
    assert not is_connection_lost(refused.value)


class _Cutter:
    """Ends the server session of the next *times* reads of the workspace's files, as they are sent."""

    def __init__(self, db: Any, times: int) -> None:
        self.db, self.left, self.reads = db, times, 0

    def __enter__(self) -> _Cutter:
        event.listen(self.db.engine.sync_engine, "before_cursor_execute", self._before, retval=True)
        return self

    def __exit__(self, *_exc: object) -> None:
        event.remove(self.db.engine.sync_engine, "before_cursor_execute", self._before)

    def _before(self, _conn: Any, _cursor: Any, statement: str, parameters: Any, _context: Any, _many: bool) -> Any:
        if _FILES in statement and statement.startswith("SELECT"):
            self.reads += 1
            if self.left:
                self.left -= 1
                # The statement itself ends its session: the cut always lands while it runs.
                statement = statement.replace(
                    _FILES, f"{_FILES}, (SELECT pg_terminate_backend(pg_backend_pid()), pg_sleep(5)) AS cut"
                )
        return statement, parameters


async def _workspace(db: Any) -> tuple[WorkspaceStore, uuid.UUID]:
    async with db.sessions() as session:
        user = User(email="lost@example.com", full_name="lost")
        session.add(user)
        await session.flush()
        conversation = Conversation(user_id=user.id, channel="web")
        session.add(conversation)
        await session.commit()
        scope = WorkspaceScope(user_id=user.id, conversation_id=conversation.id)
    store = WorkspaceStore(session_factory=db.sessions, blobs=MemoryBlobs())
    record = await store.open(scope, create=True)
    assert record is not None
    entry = ManifestEntry(path="a.txt", size=3, sha256="0" * 64, mtime=1.0)
    await store.commit(record.id, [entry], [], Limits(quota_bytes=100, max_files=10))
    return store, record.id


async def test_a_workspace_read_survives_one_cut_and_answers_plainly_after_two() -> None:
    async with scratch_database(
        "lost_read", tables=ALL_TABLES, extensions=("vector",), skip_without_extensions=True
    ) as db:
        store, workspace_id = await _workspace(db)

        with _Cutter(db, times=1) as cutter:
            assert list(await store.entries(workspace_id)) == ["a.txt"]
        assert cutter.reads == 2

        async def _read() -> str:
            return ", ".join(await store.entries(workspace_id))

        executor = CallableToolExecutor()
        executor.register("read_workspace", _read)
        with _Cutter(db, times=2) as cutter:
            result = await executor.execute_tool(ToolCall(id="1", name="read_workspace", arguments={}))
        assert cutter.reads == 2
        assert result.is_error and result.failure_kind is FailureKind.STORE
        assert result.content == DATABASE_LOST_ANSWER
