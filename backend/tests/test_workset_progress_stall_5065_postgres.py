"""A workset's stall is measured from its outstanding work, and an ``auto`` workset gets an ETA (#5065).

A receipt used to say STALLED in the call that added the item, whenever the
workset had been quiet for ten minutes, and an ``auto`` workset never had a
duration sample, so it never got an estimate. A pending item also never said
what it waited on.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta

import app.models  # noqa: F401 — registers every mapper
import pytest
from app.models.knowledge_base import KnowledgeDocument
from app.models.user import User
from app.models.workset import Workset, WorksetItem
from app.services.workset import (add_item, resolve_workset, set_priority,
                                  set_summary)
from app.services.workset_read import list_items, progress_of
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import async_sessionmaker
from tests.scratch_database import ALL_TABLES, scratch_database
from tests.test_workset_auto_pass_postgres import (_after_embedding, _FakeLLM,
                                                   _patch)

pytestmark = pytest.mark.integration

_REPLY = '{"summary": "A long report on one campaign.", "priority": 60, "reason": "relevant"}'


@asynccontextmanager
async def _temp_database() -> AsyncIterator[async_sessionmaker]:
    async with scratch_database("wsstall", tables=ALL_TABLES, extensions=("vector",)) as db:
        yield db.sessions


async def _seed(session) -> tuple[User, Workset]:
    user = User(
        id=uuid.uuid4(),
        email=f"stall-{uuid.uuid4().hex[:8]}@test.local",
        full_name="Stall Test",
        hashed_password="x",
    )
    session.add(user)
    await session.flush()
    workset = await resolve_workset(session, user, key="reports", scope="global", processing="auto")
    return user, workset


async def _finish(session, workset, item_id) -> None:
    await set_summary(session, workset, item_id, "done")
    await set_priority(session, workset, item_id, 50)


async def test_an_item_added_to_a_quiet_workset_is_not_stalled():
    async with _temp_database() as factory, factory() as session:
        user, workset = await _seed(session)
        first = await add_item(session, workset, user, title="Old", content="old text", external_ref="r-0")
        await _finish(session, workset, first.item.id)
        workset.last_progress_at = datetime.now(UTC) - timedelta(minutes=20)
        await session.commit()

        await add_item(session, workset, user, title="New", content="new text", external_ref="r-1")
        await session.commit()

        result = await progress_of(session, workset)
        assert result.stalled is False
        described = result.describe()
        assert "STALLED" not in described
        # The new item's document has not been embedded yet, and the receipt says so.
        assert result.waiting_on == "document embedding (document pending)"
        assert "Outstanding work: document embedding (document pending)." in described
        assert result.suggested_wait_seconds > 0


async def test_an_item_pending_without_progress_is_stalled_with_its_stage_and_error():
    async with _temp_database() as factory, factory() as session:
        user, workset = await _seed(session)
        outcome = await add_item(session, workset, user, title="Stuck", content="text", external_ref="r-1")
        document = await session.get(KnowledgeDocument, outcome.item.knowledge_document_id)
        document.status = "ready"
        long_ago = datetime.now(UTC) - timedelta(minutes=15)
        workset.last_progress_at = datetime.now(UTC) - timedelta(minutes=30)
        await session.commit()
        await session.execute(
            update(WorksetItem)
            .where(WorksetItem.id == outcome.item.id)
            .values(
                attempt_count=1,
                error_message="The model provider answered 429 (rate limited).",
                created_at=long_ago,
                updated_at=long_ago,
            )
        )
        await session.commit()
        await session.refresh(workset)

        result = await progress_of(session, workset)
        assert result.stalled is True
        described = result.describe()
        assert "STALLED: an outstanding item has made no progress for 15 minute(s)" in described
        assert "transient retry scheduled (attempt 1" in described
        assert "last error: The model provider answered 429 (rate limited)." in described
        assert result.suggested_wait_seconds == 0

        page = await list_items(session, workset)
        assert page.items[0].stage is not None
        assert page.items[0].stage.startswith("transient retry scheduled (attempt 1")


async def test_the_automatic_pass_gives_duration_samples_and_an_eta(monkeypatch):
    async with _temp_database() as factory:
        async with factory() as session:
            user, workset = await _seed(session)
            documents = []
            for index in range(5):
                outcome = await add_item(
                    session, workset, user, title=f"Report {index}", content=f"text {index}", external_ref=f"r-{index}"
                )
                documents.append(outcome.item.knowledge_document_id)
            await session.commit()
            workset_id = workset.id

        module = _patch(monkeypatch, _FakeLLM([_REPLY] * 3))
        for document_id in documents[:3]:
            assert await _after_embedding(module, document_id) is True

        async with factory() as session:
            started = (
                (
                    await session.execute(
                        select(WorksetItem.processing_started_at).where(
                            WorksetItem.workset_id == workset_id, WorksetItem.status == "ready"
                        )
                    )
                )
                .scalars()
                .all()
            )
            assert len(started) == 3
            assert all(moment is not None for moment in started)
            result = await progress_of(session, await session.get(Workset, workset_id))
            assert result.samples >= 3
            assert result.eta_seconds is not None
            assert "No estimate yet" not in result.describe()


async def test_a_large_tool_result_into_an_idle_workset_is_embedding_then_summarised(monkeypatch):
    from app.services.builtin_tools import build_workset_tools
    from app.tools.base import (CallableToolExecutor, CompositeToolExecutor,
                                ToolCall, ToolDefinition, ToolResult)

    async def _no_queue(outcome):
        del outcome

    monkeypatch.setattr("app.services.workset.queue_pending", _no_queue)
    large = "\n".join(f"Paragraph {n}: " + "observed activity " * 6 for n in range(930))
    assert 100_000 < len(large) < 130_000

    async with _temp_database() as factory:
        async with factory() as session:
            user = User(
                id=uuid.uuid4(),
                email=f"stall-{uuid.uuid4().hex[:8]}@test.local",
                full_name="Stall Ingest",
                hashed_password="x",
            )
            session.add(user)
            await session.commit()
        _defs, executor = build_workset_tools(
            None, str(user.id), None, workset_key="agent-stall", scope="global", implicit=True
        )

        async def _ingest(text: str):
            async def _report(**_):
                return ToolResult(tool_call_id="", content=text)

            source = CallableToolExecutor()
            source.register("read_report", _report)
            composite = CompositeToolExecutor()
            composite.add_tools(
                [
                    ToolDefinition(
                        name="read_report", description="A report.", input_schema={"type": "object"}, source="mcp:test"
                    )
                ],
                source,
            )
            definitions, _ = build_workset_tools(None, "u", None)
            composite.add_tools(definitions, executor)
            return await composite.execute_tool(ToolCall(id="c", name="read_report", arguments={"to_workset": {}}))

        assert (await _ingest("A short first report.")).is_error is False
        async with factory() as session:
            workset = (await session.execute(select(Workset))).scalar_one()
            first = (await session.execute(select(WorksetItem))).scalar_one()
            await _finish(session, workset, first.id)
            workset.last_progress_at = datetime.now(UTC) - timedelta(minutes=12)
            await session.commit()
            workset_id = workset.id

        receipt = await _ingest(large)
        assert receipt.is_error is False, receipt.content
        content = str(receipt.content)
        assert "STALLED" not in content
        assert "document embedding (document pending)" in content

        async with factory() as session:
            item = (
                await session.execute(
                    select(WorksetItem).where(WorksetItem.workset_id == workset_id, WorksetItem.status == "pending")
                )
            ).scalar_one()
            item_id, document_id = item.id, item.knowledge_document_id

        llm = _FakeLLM([_REPLY])
        module = _patch(monkeypatch, llm)
        assert await _after_embedding(module, document_id) is True
        async with factory() as session:
            stored = await session.get(WorksetItem, item_id)
            assert stored.status == "ready"
            assert stored.summary == "A long report on one campaign."
            assert stored.processing_started_at is not None
