"""Parallel ``to_workset`` ingests into one workset, against a real PostgreSQL (#4203).

An agent that calls a list tool with ``to_workset`` several times in one round
sends every result to the same implicit workset. Each ingest holds the
workset's row lock from its first item to its commit, so the others wait on
it: they must all land (retried after a bounded lock wait, never cancelled by
the statement timeout), and a wait that never ends must say the workset is
busy rather than "could not store it".
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta

import app.models  # noqa: F401 — registers every mapper
import pytest
from app.models.user import User
from app.models.workset import Workset, WorksetItem
from app.services.builtin_tools import build_workset_tools
from app.services.workset import WORKSET_BUSY_MESSAGE, renew_expiry
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker
from tests.scratch_database import ALL_TABLES, scratch_database

pytestmark = pytest.mark.integration

_SPEC = {"item_start": r"^## Case \d+:", "ref_pattern": r"^## Case (\d+):", "title_pattern": r"^## (.+)$"}


def _page(first: int, count: int) -> str:
    return "\n".join(f"## Case {first + n}: case {first + n}\nBody of case {first + n}.\n" for n in range(count))


@asynccontextmanager
async def _implicit_tools(monkeypatch) -> AsyncIterator[tuple[User, object, async_sessionmaker]]:
    async def _no_enqueue(*args, **kwargs):
        del args, kwargs
        return True

    async def _no_queue(outcome):
        del outcome

    monkeypatch.setattr("app.services.workset_clustering.enqueue_clustering", _no_enqueue)
    monkeypatch.setattr("app.services.workset.queue_pending", _no_queue)
    async with scratch_database("wsparallel", tables=ALL_TABLES, extensions=("vector",)) as db:
        async with db.sessions() as session:
            user = User(
                id=uuid.uuid4(),
                email=f"par-{uuid.uuid4().hex[:8]}@test.local",
                full_name="Parallel Ingest",
                hashed_password="x",
            )
            session.add(user)
            await session.commit()
        _defs, executor = build_workset_tools(
            None,
            str(user.id),
            None,
            workset_key="agent-parallel",
            scope="global",
            implicit=True,
            # Above the 1,501 items the round stores: a count under the default
            # cap would be eviction, not a lost update.
            max_items=5000,
        )
        yield user, executor, db.sessions


async def _ingest(executor, page: str):
    from app.tools.base import (CallableToolExecutor, CompositeToolExecutor,
                                ToolCall, ToolDefinition, ToolResult)

    async def _cases(**_):
        return ToolResult(tool_call_id="", content=page)

    source = CallableToolExecutor()
    source.register("list_cases", _cases)
    composite = CompositeToolExecutor()
    composite.add_tools(
        [ToolDefinition(name="list_cases", description="Cases.", input_schema={"type": "object"}, source="mcp:test")],
        source,
    )
    definitions, _ = build_workset_tools(None, "u", None)
    composite.add_tools(definitions, executor)
    return await composite.execute_tool(ToolCall(id="c", name="list_cases", arguments={"to_workset": _SPEC}))


async def test_five_parallel_ingests_of_300_items_all_land_with_exact_counters(monkeypatch):
    async with _implicit_tools(monkeypatch) as (_user, executor, factory):
        # The workset exists before the round, as it does for an agent that
        # already used it: every call then resolves the same row.
        first = await _ingest(executor, _page(1, 1))
        assert first.is_error is False, first.content

        results = await asyncio.gather(*(_ingest(executor, _page(1000 * (n + 1), 300)) for n in range(5)))

        for result in results:
            assert result.is_error is False, result.content
            assert "300 stored (300 added" in str(result.content)
        async with factory() as session:
            ws = (await session.execute(select(Workset))).scalar_one()
            stored = await session.scalar(
                select(func.count()).where(WorksetItem.workset_id == ws.id, WorksetItem.status != "evicted")
            )
        assert stored == 1 + 5 * 300
        assert ws.item_count == stored


async def test_an_ingest_that_cannot_get_the_lock_says_the_workset_is_busy(monkeypatch):
    monkeypatch.setattr("app.services.workset.WORKSET_LOCK_TIMEOUT", "200ms")
    monkeypatch.setattr("app.services.builtin_tools.workset._INGEST_LOCK_ATTEMPTS", 2)
    monkeypatch.setattr("app.services.builtin_tools.workset._INGEST_LOCK_BACKOFF_SECONDS", 0)
    async with _implicit_tools(monkeypatch) as (_user, executor, factory):
        assert (await _ingest(executor, _page(1, 1))).is_error is False
        async with factory() as holder:
            ws = (await holder.execute(select(Workset).with_for_update())).scalar_one()
            assert ws is not None
            result = await _ingest(executor, _page(100, 3))
            await holder.rollback()

        assert result.is_error is True
        content = str(result.content)
        assert WORKSET_BUSY_MESSAGE in content
        assert "could not store it" not in content
        # Nothing of the refused call was kept.
        async with factory() as session:
            assert await session.scalar(select(func.count()).select_from(WorksetItem)) == 1


async def test_a_resolve_does_not_write_the_row_when_nothing_changes(monkeypatch):
    """A reader must not queue behind an ingest: with the row locked, the next
    call still resolves the workset and reads it."""
    monkeypatch.setattr("app.services.workset.WORKSET_LOCK_TIMEOUT", "200ms")
    async with _implicit_tools(monkeypatch) as (_user, executor, factory):
        assert (await _ingest(executor, _page(1, 2))).is_error is False
        async with factory() as holder:
            (await holder.execute(select(Workset).with_for_update())).scalar_one()
            from app.tools.base import ToolCall

            listed = await executor.execute_tool(ToolCall(id="l", name="workset_list_items", arguments={}))
            await holder.rollback()
        assert "case 1" in str(listed.content)


def test_renew_expiry_moves_only_by_more_than_the_step():
    ws = Workset(expires_at=datetime(2026, 12, 8, tzinfo=UTC))
    assert renew_expiry(ws, ws.expires_at + timedelta(minutes=10)) is False
    assert ws.expires_at == datetime(2026, 12, 8, tzinfo=UTC)
    target = ws.expires_at + timedelta(hours=2)
    assert renew_expiry(ws, target) is True
    assert ws.expires_at == target
    assert renew_expiry(ws, None) is False
    empty = Workset(expires_at=None)
    assert renew_expiry(empty, target) is True
