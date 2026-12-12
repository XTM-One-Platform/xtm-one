"""Knowledge documents wait as ``deferred`` while AI is not usable (#5185).

On Community Edition, or a deployment whose trial expired with its AI
configuration left in place, the worker refuses every embedding job and the
recovery sweeps are off. A document left ``pending`` was then counted as
re-indexing forever. Each transition of the fix is pinned here:

* a refused job turns its ``pending`` document ``deferred``;
* the autonomous tick with AI off defers every ``pending`` document and every
  ``processing`` one whose worker is gone (stuck rows reconciled, no manual step);
* the tick with AI usable again re-queues the deferred documents;
* ``deferred`` is never counted as work in progress.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any, cast
from unittest.mock import AsyncMock

import pytest
from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.knowledge_base import KnowledgeDocument
from app.services import kb_helpers


def _sql(statement: Any) -> str:
    dialect: Any = postgresql.dialect()  # type: ignore[no-untyped-call]
    compiled = statement.compile(dialect=dialect, compile_kwargs={"literal_binds": True})
    return str(compiled)


class _Result:
    def __init__(self, rows: list[KnowledgeDocument] | None = None, rowcount: int = 0) -> None:
        self._rows = list(rows or [])
        self.rowcount = rowcount

    def scalars(self) -> _Result:
        return self

    def all(self) -> list[KnowledgeDocument]:
        return list(self._rows)


class _Session:
    """Records the statements and commits; answers a fixed result."""

    def __init__(self, result: _Result) -> None:
        self.result = result
        self.statements: list[Any] = []
        self.commits = 0

    async def execute(self, statement: Any, *args: Any, **kwargs: Any) -> _Result:
        self.statements.append(statement)
        return self.result

    async def commit(self) -> None:
        self.commits += 1

    async def __aenter__(self) -> _Session:
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False


def _db(session: _Session) -> AsyncSession:
    return cast(AsyncSession, session)


def _doc(status: str) -> KnowledgeDocument:
    doc = KnowledgeDocument(id=uuid.uuid4(), knowledge_base_id=uuid.uuid4(), status=status)
    doc.updated_at = datetime.now(UTC) - timedelta(hours=2)
    return doc


@pytest.mark.asyncio
async def test_ai_off_defers_pending_and_dead_processing_documents() -> None:
    session = _Session(_Result(rowcount=10))
    deferred = await kb_helpers.defer_documents_while_ai_unavailable(_db(session), processing_threshold_seconds=600)
    assert deferred == 10
    assert session.commits == 1
    sql = _sql(session.statements[0])
    assert sql.startswith("UPDATE knowledge_documents SET status='deferred'")
    # Every pending row, and a processing row only past the threshold: a job
    # that started before AI went off is left to finish.
    assert "knowledge_documents.status = 'pending'" in sql
    assert "knowledge_documents.status = 'processing' AND knowledge_documents.updated_at <" in sql
    # Never touches a ready, error or already deferred document.
    assert "'ready'" not in sql and "'error'" not in sql


@pytest.mark.asyncio
async def test_ai_off_with_nothing_stuck_defers_nothing() -> None:
    session = _Session(_Result(rowcount=0))
    assert await kb_helpers.defer_documents_while_ai_unavailable(_db(session), processing_threshold_seconds=600) == 0


@pytest.mark.asyncio
async def test_ai_back_requeues_deferred_documents(monkeypatch: pytest.MonkeyPatch) -> None:
    docs = [_doc(kb_helpers.DEFERRED_STATUS) for _ in range(3)]
    session = _Session(_Result(rows=docs))
    enqueue = AsyncMock()
    monkeypatch.setattr(kb_helpers, "enqueue_reembedding", enqueue)

    requeued = await kb_helpers.requeue_deferred_documents(_db(session), batch_size=50)

    assert requeued == 3
    assert all(d.status == "pending" for d in docs)
    # The status flip is committed before the enqueue, so the worker reads 'pending'.
    assert session.commits == 1
    enqueue.assert_awaited_once_with([str(d.id) for d in docs])
    sql = _sql(session.statements[0])
    assert "knowledge_documents.status = 'deferred'" in sql
    assert "FOR UPDATE SKIP LOCKED" in sql
    assert "LIMIT 50" in sql


@pytest.mark.asyncio
async def test_ai_back_with_nothing_deferred_enqueues_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    session = _Session(_Result(rows=[]))
    enqueue = AsyncMock()
    monkeypatch.setattr(kb_helpers, "enqueue_reembedding", enqueue)
    assert await kb_helpers.requeue_deferred_documents(_db(session)) == 0
    enqueue.assert_not_awaited()
    assert session.commits == 0


@pytest.mark.asyncio
async def test_refused_job_defers_its_pending_document(monkeypatch: pytest.MonkeyPatch) -> None:
    session = _Session(_Result(rowcount=1))
    monkeypatch.setattr(kb_helpers, "async_session", lambda: session)
    doc_id = str(uuid.uuid4())
    assert await kb_helpers.defer_document(doc_id) is True
    sql = _sql(session.statements[0])
    assert sql.startswith("UPDATE knowledge_documents SET status='deferred'")
    assert f"knowledge_documents.id = '{doc_id}'" in sql
    # Only a pending row: a document another path already settled is left alone.
    assert "knowledge_documents.status = 'pending'" in sql


@pytest.mark.asyncio
async def test_refused_job_never_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom() -> _Session:
        raise RuntimeError("db down")

    monkeypatch.setattr(kb_helpers, "async_session", boom)
    assert await kb_helpers.defer_document(str(uuid.uuid4())) is False


def test_deferred_is_not_counted_as_in_progress() -> None:
    """The KB response counts ``pending`` and ``processing`` as in progress:
    the banner's count. ``deferred`` is neither."""
    assert kb_helpers.DEFERRED_STATUS not in {"pending", "processing"}
