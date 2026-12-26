"""One lock order between a workset ingest and the automatic pass, on a real PostgreSQL (#6664).

An ingest holds its workset's row and then locks the documents it evicts or
revises. The automatic pass used to lock the document first and the workset
second, so the two deadlocked whenever they met on one document. Both now lock
the workset, then the document, then the item. The tests of the ORDER run with
every retry switched off; the others give a writer that still locks the other
way round, whose deadlock is retried.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from typing import Any

import pytest
from sqlalchemy import func, select
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import async_sessionmaker

import app.models  # noqa: F401 — registers every mapper
from app.models.knowledge_base import KnowledgeDocument
from app.models.user import User
from app.models.workset import Workset, WorksetItem
from app.services import workset_processing
from app.services.builtin_tools import build_workset_tools
from app.services.workset import WORKSET_BUSY_MESSAGE, purge_workset, resolve_workset
from app.tools.base import (
    CallableToolExecutor,
    CompositeToolExecutor,
    ToolCall,
    ToolDefinition,
    ToolResult,
)
from tests.scratch_database import ALL_TABLES, LOCK_WAITERS_IN_THIS_DATABASE, scratch_database

pytestmark = pytest.mark.integration

_SPEC = {"item_start": r"^## Case \d+:", "ref_pattern": r"^## Case (\d+):", "title_pattern": r"^## (.+)$"}
_REPLY = json.dumps({"summary": "What the case says.", "priority": 50, "reason": "ordinary"})


class _Response:
    tool_calls = None
    content = _REPLY


class _LLM:
    def __init__(self) -> None:
        self.calls = 0

    async def chat(self, **_kwargs: Any) -> _Response:
        self.calls += 1
        return _Response()


def _page(*cases: int, text: str = "Body") -> str:
    return "\n".join(f"## Case {n}: case {n}\n{text} of case {n}, long enough to read.\n" for n in cases)


@asynccontextmanager
async def _tools(monkeypatch, *, max_items: int = 100) -> AsyncIterator[tuple[User, Any, async_sessionmaker, _LLM]]:
    llm = _LLM()

    async def _resolve(_db, _settings, **_kwargs):
        return llm, "test-model"

    async def _routing(_db):
        return None, None

    async def _no_enqueue(*_args, **_kwargs):
        return True

    async def _no_queue(_outcome):
        return None

    monkeypatch.setattr("app.services.flow_llm.resolve_llm", _resolve)
    monkeypatch.setattr("app.services.flow_llm.routing_model", _routing)
    monkeypatch.setattr("app.services.workset_clustering.enqueue_clustering", _no_enqueue)
    monkeypatch.setattr("app.services.workset.queue_pending", _no_queue)
    async with scratch_database("wslockorder", tables=ALL_TABLES, extensions=("vector",)) as db:
        async with db.sessions() as session:
            user = User(
                id=uuid.uuid4(),
                email=f"order-{uuid.uuid4().hex[:8]}@test.local",
                full_name="Lock Order",
                hashed_password="x",
            )
            session.add(user)
            await session.commit()
        _defs, executor = build_workset_tools(
            None, str(user.id), None, workset_key="agent-order", scope="global", implicit=True, max_items=max_items
        )
        yield user, executor, db.sessions, llm


async def _ingest(executor: Any, page: str) -> ToolResult:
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


def _no_retry(monkeypatch) -> None:
    monkeypatch.setattr("app.services.builtin_tools.workset._INGEST_LOCK_ATTEMPTS", 1)
    monkeypatch.setattr(workset_processing, "_DEADLOCK_ATTEMPTS", 1, raising=False)


async def _embedded(factory: async_sessionmaker) -> None:
    async with factory() as session:
        for document in (await session.execute(select(KnowledgeDocument))).scalars():
            document.status = "ready"
        await session.commit()


async def _item(factory: async_sessionmaker, ref: str) -> WorksetItem:
    async with factory() as session:
        return (await session.execute(select(WorksetItem).where(WorksetItem.external_ref == ref))).scalar_one()


async def _next_evicted(factory: async_sessionmaker) -> WorksetItem:
    """Unscored, undated items go in id order."""
    async with factory() as session:
        return (await session.execute(select(WorksetItem).order_by(WorksetItem.id).limit(1))).scalar_one()


async def _until_somebody_waits(factory: async_sessionmaker) -> None:
    for _ in range(200):
        async with factory() as session:
            if await session.scalar(LOCK_WAITERS_IN_THIS_DATABASE):
                return
        await asyncio.sleep(0.02)
    raise AssertionError("nothing ever waited on a lock")


async def _assert_counters_match(factory: async_sessionmaker) -> None:
    async with factory() as session:
        for workset in (await session.execute(select(Workset))).scalars():
            rows = (
                (await session.execute(select(WorksetItem).where(WorksetItem.workset_id == workset.id))).scalars().all()
            )
            live = [row for row in rows if row.status != "evicted"]
            assert workset.item_count == len(live)
            assert workset.evicted_count == len(rows) - len(live)
            assert workset.content_chars == sum(row.content_chars for row in live)


def _hold_the_document(monkeypatch, factory: async_sessionmaker) -> asyncio.Event:
    """The pass keeps its document until another transaction waits on a lock."""
    held = asyncio.Event()
    real = workset_processing._document_now

    async def _held(db, document_id):
        document = await real(db, document_id)
        if not held.is_set():
            held.set()
            await _until_somebody_waits(factory)
        return document

    monkeypatch.setattr(workset_processing, "_document_now", _held)
    return held


async def _pass_meets(held: asyncio.Event, document_id: uuid.UUID, executor: Any, page: str) -> ToolResult:
    running = asyncio.create_task(workset_processing.run_auto_pass(document_id))
    await asyncio.wait_for(held.wait(), 20)
    result = await _ingest(executor, page)
    await running
    return result


# ── The order, with no retry to hide a deadlock ──────────────────────────────


async def test_an_ingest_that_evicts_the_item_being_summarised_does_not_deadlock(monkeypatch, caplog):
    _no_retry(monkeypatch)
    async with _tools(monkeypatch, max_items=2) as (_user, executor, factory, _llm):
        assert (await _ingest(executor, _page(1, 2))).is_error is False
        await _embedded(factory)
        target = await _next_evicted(factory)
        held = _hold_the_document(monkeypatch, factory)

        result = await _pass_meets(held, target.knowledge_document_id, executor, _page(3))

        assert result.is_error is False, result.content
        assert "deadlock" not in caplog.text
        evicted = await _item(factory, target.external_ref)
        assert evicted.status == "evicted"
        assert evicted.summary == "What the case says."
        await _assert_counters_match(factory)


@pytest.mark.parametrize("cases", [(1,), (1, 2, 3)], ids=["one item", "a later one of several"])
async def test_an_ingest_that_revises_the_item_being_summarised_does_not_deadlock(monkeypatch, caplog, cases):
    _no_retry(monkeypatch)
    async with _tools(monkeypatch) as (_user, executor, factory, _llm):
        assert (await _ingest(executor, _page(*cases))).is_error is False
        await _embedded(factory)
        target = await _item(factory, str(cases[-1]))
        held = _hold_the_document(monkeypatch, factory)

        result = await _pass_meets(held, target.knowledge_document_id, executor, _page(*cases, text="Corrected body"))

        assert result.is_error is False, result.content
        assert f"{len(cases)} revised" in str(result.content)
        assert "deadlock" not in caplog.text
        for case in cases:
            assert (await _item(factory, str(case))).revision == target.revision + 1
        await _assert_counters_match(factory)


async def test_one_document_behind_two_worksets_does_not_deadlock(monkeypatch, caplog):
    """The pass locks every workset behind the document before the document."""
    _no_retry(monkeypatch)
    async with _tools(monkeypatch) as (user, executor, factory, _llm):
        assert (await _ingest(executor, _page(1))).is_error is False
        await _embedded(factory)
        async with factory() as session:
            item = (await session.execute(select(WorksetItem))).scalar_one()
            item.summary, item.priority_score = "Given.", 70
            other = await resolve_workset(
                session, await session.get(User, user.id), key="borrower", scope="global", processing="auto"
            )
            session.add(
                WorksetItem(
                    id=uuid.uuid4(),
                    workset_id=other.id,
                    external_ref="borrowed",
                    title="The same document",
                    source_type="knowledge_document",
                    knowledge_document_id=item.knowledge_document_id,
                    document_is_foreign=True,
                    summary="Given.",
                    priority_score=60,
                    status="pending",
                )
            )
            other.item_count += 1
            document_id = item.knowledge_document_id
            await session.commit()
        held = _hold_the_document(monkeypatch, factory)

        result = await _pass_meets(held, document_id, executor, _page(1, text="Corrected body"))

        assert result.is_error is False, result.content
        assert "deadlock" not in caplog.text
        assert (await _item(factory, "borrowed")).status == "ready"
        assert (await _item(factory, "1")).revision == item.revision + 1
        await _assert_counters_match(factory)


async def test_a_purge_waits_for_the_workset_before_it_locks_a_document(monkeypatch):
    async with _tools(monkeypatch) as (_user, executor, factory, _llm):
        assert (await _ingest(executor, _page(1))).is_error is False
        document_id = (await _item(factory, "1")).knowledge_document_id

        async def _purge() -> None:
            async with factory() as session:
                await purge_workset(session, (await session.execute(select(Workset))).scalar_one())
                await session.commit()

        async with factory() as holder:
            (await holder.execute(select(Workset).with_for_update())).scalar_one()
            purging = asyncio.create_task(_purge())
            await _until_somebody_waits(factory)
            # Refused at once if the purge already held it.
            assert await holder.get(KnowledgeDocument, document_id, with_for_update={"nowait": True}) is not None
            await holder.rollback()
        await purging

        async with factory() as session:
            for model in (Workset, WorksetItem, KnowledgeDocument):
                assert await session.scalar(select(func.count()).select_from(model)) == 0


async def test_a_bulk_delete_purges_its_worksets_in_id_order(monkeypatch):
    from app.api.v1.worksets import WorksetBulkDeleteRequest, bulk_delete_worksets

    purged: list[uuid.UUID] = []

    async def _record(_db, workset):
        purged.append(workset.id)

    async with _tools(monkeypatch) as (user, _executor, factory, _llm):
        ids = [uuid.UUID(int=n) for n in (3, 1, 2)]
        async with factory() as session:
            for workset_id in ids:
                session.add(Workset(id=workset_id, user_id=user.id, key=f"bulk-{workset_id.int}"))
                await session.flush()
            await session.commit()
            monkeypatch.setattr("app.services.workset.purge_workset", _record)
            body = WorksetBulkDeleteRequest(ids=[str(workset_id) for workset_id in ids])
            await bulk_delete_worksets(body, user=await session.get(User, user.id), db=session)
    assert purged == sorted(ids)


# ── A writer that locks the other way round ──────────────────────────────────


async def _document_then_workset(
    factory: async_sessionmaker, document_id: uuid.UUID, workset_id: uuid.UUID, held: asyncio.Event, **lock: Any
) -> None:
    async with factory() as session:
        await session.get(KnowledgeDocument, document_id, with_for_update=lock or True)
        held.set()
        # The other side waits first, so it is the one PostgreSQL ends.
        await _until_somebody_waits(factory)
        await session.get(Workset, workset_id, with_for_update=True)
        await session.rollback()


@pytest.mark.parametrize("evicts", [True, False], ids=["evicts", "revises"])
async def test_an_ingest_ended_by_a_deadlock_is_retried_and_stored(monkeypatch, evicts):
    async with _tools(monkeypatch, max_items=2) as (_user, executor, factory, _llm):
        assert (await _ingest(executor, _page(1, 2))).is_error is False
        target = await _next_evicted(factory) if evicts else await _item(factory, "1")
        held = asyncio.Event()
        opposite = asyncio.create_task(
            _document_then_workset(factory, target.knowledge_document_id, target.workset_id, held, read=True)
        )
        await asyncio.wait_for(held.wait(), 20)

        result = await _ingest(executor, _page(3) if evicts else _page(1, text="Corrected body"))
        await opposite

        assert result.is_error is False, result.content
        await _assert_counters_match(factory)
        async with factory() as session:
            assert (await session.execute(select(Workset))).scalar_one().item_count == 2


async def test_a_pass_ended_by_a_deadlock_keeps_its_answer(monkeypatch):
    """Retried where it stands: one model call, no attempt spent."""
    async with _tools(monkeypatch) as (_user, executor, factory, llm):
        assert (await _ingest(executor, _page(1))).is_error is False
        await _embedded(factory)
        target = await _item(factory, "1")
        held = asyncio.Event()
        opposite = asyncio.create_task(
            _document_then_workset(factory, target.knowledge_document_id, target.workset_id, held)
        )
        await asyncio.wait_for(held.wait(), 20)

        assert await workset_processing.run_auto_pass(target.knowledge_document_id) is True
        await opposite

        done = await _item(factory, "1")
        assert (done.status, done.attempt_count, done.summary) == ("ready", 0, "What the case says.")
        assert llm.calls == 1


# ── Past the retries ─────────────────────────────────────────────────────────


class _DriverError(Exception):
    def __init__(self, message: str, sqlstate: str) -> None:
        super().__init__(message)
        self.sqlstate = sqlstate


def _raises(sqlstate: str, message: str) -> Callable[..., Any]:
    async def _raise(*_args, **_kwargs):
        raise DBAPIError("SELECT 1", {}, _DriverError(message, sqlstate))

    return _raise


async def test_a_pass_that_always_deadlocks_is_run_again_and_counts_no_attempt(monkeypatch):
    requeued: list[uuid.UUID] = []

    async def _requeue(document_id, _attempt, *, key):
        assert key
        requeued.append(document_id)
        return True

    async with _tools(monkeypatch) as (_user, executor, factory, _llm):
        assert (await _ingest(executor, _page(1))).is_error is False
        await _embedded(factory)
        target = await _item(factory, "1")
        monkeypatch.setattr(workset_processing, "_requeue", _requeue)
        with monkeypatch.context() as patched:
            patched.setattr(workset_processing, "_record_verdict", _raises("40P01", "deadlock detected"))
            assert await workset_processing.run_auto_pass(target.knowledge_document_id) is False

        assert requeued == [target.knowledge_document_id]
        waiting = await _item(factory, "1")
        assert (waiting.status, waiting.attempt_count, waiting.error_message) == ("pending", 0, None)

        assert await workset_processing.run_auto_pass(target.knowledge_document_id) is True
        assert (await _item(factory, "1")).status == "ready"


async def test_a_pass_that_always_deadlocks_and_cannot_be_queued_leaves_nothing_pending(monkeypatch):
    async def _no_requeue(*_args, **_kwargs):
        return False

    async with _tools(monkeypatch) as (_user, executor, factory, _llm):
        assert (await _ingest(executor, _page(1))).is_error is False
        await _embedded(factory)
        target = await _item(factory, "1")
        monkeypatch.setattr(workset_processing, "_requeue", _no_requeue)
        real = workset_processing._record_verdict

        async def _deadlocked_on_the_answer(db, workset, item, verdict):
            if verdict.ok:
                await _raises("40P01", "deadlock detected")()
            return await real(db, workset, item, verdict)

        monkeypatch.setattr(workset_processing, "_record_verdict", _deadlocked_on_the_answer)
        assert await workset_processing.run_auto_pass(target.knowledge_document_id) is False
        assert (await _item(factory, "1")).status == "failed"


async def test_a_deadlock_on_every_attempt_says_the_workset_is_busy(monkeypatch):
    monkeypatch.setattr("app.services.builtin_tools.workset._INGEST_LOCK_BACKOFF_SECONDS", 0)
    async with _tools(monkeypatch) as (_user, executor, factory, _llm):
        monkeypatch.setattr("app.services.workset.add_item", _raises("40P01", "deadlock detected"))

        content = str((await _ingest(executor, _page(1))).content)
        assert WORKSET_BUSY_MESSAGE in content
        assert "same call can be sent again" in content
        assert "could not store it" not in content
        assert "corrected to_workset" not in content

        added = await executor.execute_tool(ToolCall(id="a", name="workset_add_item", arguments={"title": "One"}))
        assert WORKSET_BUSY_MESSAGE in str(added.content)

        async with factory() as session:
            assert await session.scalar(select(func.count()).select_from(WorksetItem)) == 0


async def test_an_ingest_starts_no_attempt_past_its_retry_budget(monkeypatch):
    monkeypatch.setattr("app.services.builtin_tools.workset._INGEST_RETRY_BUDGET_SECONDS", 0)
    attempts = 0

    async def _deadlock(*_args, **_kwargs):
        nonlocal attempts
        attempts += 1
        await _raises("40P01", "deadlock detected")()

    async with _tools(monkeypatch) as (_user, executor, _factory, _llm):
        monkeypatch.setattr("app.services.workset.add_item", _deadlock)
        assert WORKSET_BUSY_MESSAGE in str((await _ingest(executor, _page(1))).content)
        assert attempts == 1


@pytest.mark.parametrize(
    ("sqlstate", "said"),
    [("57P01", "The same call can be sent again"), ("22021", "The same call is likely to fail again")],
)
async def test_a_storage_error_says_whether_the_same_call_can_be_sent_again(monkeypatch, sqlstate, said):
    async with _tools(monkeypatch) as (_user, executor, _factory, _llm):
        monkeypatch.setattr("app.services.workset.add_item", _raises(sqlstate, "refused"))
        content = str((await _ingest(executor, _page(1))).content)
        assert "could not store it" in content
        assert said in content
        assert "corrected to_workset" not in content
