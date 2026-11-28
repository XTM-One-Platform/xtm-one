"""#2819: a spent ROLLING budget defers an item, it never fails it for good.

An implicit workset's automatic-summarisation budget is rolling: once spent,
it replenishes when its window rolls. An item the pass reaches meanwhile used
to end ``failed`` ("failed permanently") and nothing summarised it after the
replenishment. It now stays ``pending`` with the budget's message, the coverage
counts it as deferred until the reset (settled for a waiter, never complete),
and a pass is scheduled for the reset, which summarises it. A lifetime ceiling
keeps the terminal failure (test_workset_auto_pass_postgres).
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker

import app.models  # noqa: F401 — registers every mapper
from app.core.config import settings
from app.models.knowledge_base import KnowledgeDocument
from app.models.user import User
from app.models.workset import Workset, WorksetItem
from app.services.workset import add_item, resolve_workset
from app.services.workset_read import coverage_of, progress_of
from tests.scratch_database import ALL_TABLES, scratch_database

pytestmark = pytest.mark.integration


@asynccontextmanager
async def _temp_database() -> AsyncIterator[async_sessionmaker]:
    async with scratch_database("wsdefer", tables=ALL_TABLES, extensions=("vector",)) as db:
        yield db.sessions


@dataclass
class _FakeResponse:
    content: str | None = None
    tool_calls: list | None = None


@dataclass
class _FakeLLM:
    replies: list[str]
    calls: list[dict[str, Any]] = field(default_factory=list)

    async def chat(self, **kwargs) -> _FakeResponse:
        self.calls.append(kwargs)
        if not self.replies:
            raise AssertionError("the pass called the model once too often")
        return _FakeResponse(content=self.replies.pop(0))


@pytest.fixture(autouse=True)
def _defaults(monkeypatch):
    monkeypatch.setattr(settings, "workset_implicit_idle_days", 30)
    monkeypatch.setattr(settings, "workset_implicit_budget_window_hours", 24)

    async def _no_enqueue(*args, **kwargs):
        del args, kwargs
        return True

    monkeypatch.setattr("app.services.kb_helpers.enqueue_document_processing", _no_enqueue)
    monkeypatch.setattr("app.services.workset_clustering.enqueue_clustering", _no_enqueue)


def _patch(monkeypatch, llm, scheduled: list, *, queue_up: bool = True):
    from app.services import workset_processing as module

    async def _resolve(db, llm_settings, *, user_id, fallback_model=None, fallback_provider_id=None):
        return llm, "test-model"

    async def _routing(db):
        return None, None

    async def _schedule_pass(document_id, *, key, delay):
        scheduled.append((document_id, key, delay))
        return queue_up

    monkeypatch.setattr("app.services.flow_llm.resolve_llm", _resolve)
    monkeypatch.setattr("app.services.flow_llm.routing_model", _routing)
    monkeypatch.setattr(module, "_schedule_pass", _schedule_pass)
    return module


async def _run(module, document_id):
    from app.core.database import async_session

    async with async_session() as session:
        document = await session.get(KnowledgeDocument, document_id)
        if document is not None and document.status != "ready":
            document.status = "ready"
            await session.commit()
    return await module.run_auto_pass(document_id)


async def _spent_implicit_item(session):
    user = User(
        id=uuid.uuid4(),
        email=f"defer-{uuid.uuid4().hex[:8]}@test.local",
        full_name="Deferral Test",
        hashed_password="x",
    )
    session.add(user)
    await session.flush()
    ws = await resolve_workset(session, user, key="sweep", scope="global", implicit=True, max_auto_calls=1)
    ws.auto_calls_used = 1
    ws.auto_calls_window_started_at = datetime.now(UTC) - timedelta(hours=1)
    outcome = await add_item(session, ws, user, title="CVE-2025-0411", content="A" * 400, external_ref="c-1")
    await session.commit()
    return ws, outcome.item


async def test_a_spent_rolling_budget_defers_the_item_and_the_reset_summarises_it(monkeypatch):
    async with _temp_database() as factory:
        async with factory() as session:
            ws, item = await _spent_implicit_item(session)
            ws_id, item_id, document_id = ws.id, item.id, item.knowledge_document_id

        scheduled: list = []
        llm = _FakeLLM(['{"summary": "A 7-Zip flaw.", "priority": 70}'])
        module = _patch(monkeypatch, llm, scheduled)

        assert await _run(module, document_id) is False
        assert llm.calls == [], "the refusal comes before the call"

        async with factory() as session:
            stored = await session.get(WorksetItem, item_id)
            assert stored.status == "pending", "a budget wait is not a failure"
            assert (stored.error_message or "").startswith("This workset's automatic summarisation budget is spent")
            assert "summarised automatically" in stored.error_message
            assert stored.attempt_count == 0, "nothing was tried"
            ws = await session.get(Workset, ws_id)
            coverage = await coverage_of(session, ws)
            assert coverage.deferred == 1
            assert coverage.deferred_until is not None
            assert coverage.settled is True, "a waiter does not watch a window hours away"
            assert coverage.complete is False
            described = coverage.describe()
            assert "1 deferred until" in described
            assert "failed permanently" not in described
            assert "refused" not in described
            progress = await progress_of(session, ws)
            assert progress.suggested_wait_seconds == 0
            assert "deferred until" in progress.describe()

        # One pass is scheduled for the reset, keyed to the document and window.
        assert len(scheduled) == 1
        scheduled_doc, key, delay = scheduled[0]
        assert scheduled_doc == document_id
        assert key.startswith(f"workset-budget-resume-{document_id}-")
        assert timedelta(hours=22) < timedelta(seconds=delay) <= timedelta(hours=23, minutes=1)

        # The window rolls: the scheduled pass summarises the item.
        async with factory() as session:
            ws = await session.get(Workset, ws_id)
            ws.auto_calls_window_started_at = datetime.now(UTC) - timedelta(hours=25)
            await session.commit()
        assert await _run(module, document_id) is True
        async with factory() as session:
            stored = await session.get(WorksetItem, item_id)
            assert stored.status == "ready"
            assert stored.error_message is None
            assert stored.summary == "A 7-Zip flaw."
            coverage = await coverage_of(session, await session.get(Workset, ws_id))
            assert coverage.deferred == 0


async def test_a_deferral_whose_resume_cannot_be_queued_fails_the_item(monkeypatch):
    """No row waits on nothing: an unreachable queue fails the deferred item."""
    async with _temp_database() as factory:
        async with factory() as session:
            _ws, item = await _spent_implicit_item(session)
            item_id, document_id = item.id, item.knowledge_document_id

        scheduled: list = []
        module = _patch(monkeypatch, _FakeLLM([]), scheduled, queue_up=False)
        await _run(module, document_id)

        assert len(scheduled) == 1
        async with factory() as session:
            stored = await session.get(WorksetItem, item_id)
            assert stored.status == "failed"
            assert "workset_set_summary" in (stored.error_message or "")


async def test_an_agent_summary_finishes_a_deferred_item(monkeypatch):
    from app.services.workset import set_priority, set_summary

    async with _temp_database() as factory:
        async with factory() as session:
            ws, item = await _spent_implicit_item(session)
            ws_id, item_id, document_id = ws.id, item.id, item.knowledge_document_id

        module = _patch(monkeypatch, _FakeLLM([]), [])
        await _run(module, document_id)

        async with factory() as session:
            ws = await session.get(Workset, ws_id)
            await set_summary(session, ws, item_id, "Read by hand.")
            await set_priority(session, ws, item_id, 50)
            await session.commit()
            stored = await session.get(WorksetItem, item_id)
            assert stored.status == "ready"
            assert stored.error_message is None
            assert (await coverage_of(session, ws)).deferred == 0
