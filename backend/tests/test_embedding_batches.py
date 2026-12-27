"""Documents are embedded in batches, paced on a throttle, and never stored in part."""

import asyncio
import uuid
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import httpx
import openai
import pytest

from app.llm.base import BaseLLMProvider
from app.models.knowledge_base import KnowledgeBase, KnowledgeDocument
from app.services import document_processor


def _status_error(status: int, error: dict[str, Any]) -> openai.APIStatusError:
    response = httpx.Response(status, request=httpx.Request("POST", "http://gateway/v1/embeddings"))
    return openai.APIStatusError("refused", response=response, body={"error": error})


def _throttled(retry_after: float = 3) -> openai.APIStatusError:
    return _status_error(502, {"code": "provider_error", "retryable": True, "retry_after_seconds": retry_after})


class _Provider(BaseLLMProvider):
    """Answers each batch from a script of exceptions, then with vectors."""

    embed_batch_size = 2

    def __init__(self, *script: Exception | None) -> None:
        self.script = list(script)
        self.batches: list[list[str]] = []
        self.singles: list[str] = []

    async def embed_batch(self, texts: list[str], model: str | None = None) -> list[list[float]]:
        self.batches.append(list(texts))
        outcome = self.script.pop(0) if self.script else None
        if outcome is not None:
            raise outcome
        return [[1.0, 0.0] for _ in texts]

    async def embed(self, text: str, model: str | None = None) -> list[float]:
        self.singles.append(text)
        if text == "bad":
            raise _status_error(400, {"code": "bad_request"})
        return [1.0, 0.0]

    async def chat(self, *args: Any, **kwargs: Any) -> Any:
        raise NotImplementedError

    async def list_models(self) -> list[Any]:
        return []


@pytest.fixture
def sleeps(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    slept = AsyncMock()
    monkeypatch.setattr(asyncio, "sleep", slept)
    return slept


async def _collect(provider: _Provider, chunks: list[str]) -> list[tuple[list[str], list[list[float] | Exception]]]:
    return [item async for item in document_processor.embed_in_batches(provider, chunks, "m")]


@pytest.mark.asyncio
async def test_chunks_go_out_in_batches(sleeps: AsyncMock) -> None:
    provider = _Provider()

    await _collect(provider, ["a", "b", "c"])

    assert provider.batches == [["a", "b"], ["c"]]
    assert sleeps.await_count == 0


@pytest.mark.asyncio
async def test_a_throttled_batch_waits_what_is_asked_then_succeeds(sleeps: AsyncMock) -> None:
    provider = _Provider(_throttled(3))

    [(_batch, results)] = await _collect(provider, ["a", "b"])

    assert results == [[1.0, 0.0], [1.0, 0.0]]
    [delay] = [call.args[0] for call in sleeps.await_args_list]
    assert 3 <= delay <= 4


@pytest.mark.asyncio
async def test_a_wait_past_the_budget_fails_without_sleeping(sleeps: AsyncMock) -> None:
    error = _throttled(600)
    provider = _Provider(error)

    [(_batch, results)] = await _collect(provider, ["a", "b"])

    assert results == [error, error]
    assert sleeps.await_count == 0


@pytest.mark.asyncio
async def test_a_refused_batch_is_sent_one_text_at_a_time(sleeps: AsyncMock) -> None:
    provider = _Provider(_status_error(400, {"code": "bad_request"}))

    [(_batch, results)] = await _collect(provider, ["ok", "bad"])

    assert provider.singles == ["ok", "bad"]
    assert results[0] == [1.0, 0.0]
    assert isinstance(results[1], openai.APIStatusError)


class _Session:
    def __init__(self, doc: KnowledgeDocument, kb: KnowledgeBase) -> None:
        self.rows: list[Any] = [doc, kb]
        self.added: list[Any] = []

    async def __aenter__(self) -> "_Session":
        return self

    async def __aexit__(self, *_exc: object) -> bool:
        return False

    async def execute(self, _statement: object) -> SimpleNamespace:
        # A third statement would be the delete of the stored vectors.
        row = self.rows.pop(0)
        return SimpleNamespace(scalar_one_or_none=lambda: row)

    async def commit(self) -> None:
        pass

    async def rollback(self) -> None:
        pass

    def add(self, value: object) -> None:
        self.added.append(value)

    def expunge(self, value: object) -> None:
        pass

    async def get(self, _model: object, _key: object) -> None:
        return None


@pytest.mark.asyncio
async def test_a_document_missing_a_chunk_is_not_ready_and_keeps_its_vectors(
    monkeypatch: pytest.MonkeyPatch, sleeps: AsyncMock
) -> None:
    kb = KnowledgeBase(id=uuid.uuid4(), user_id=uuid.uuid4(), name="KB", chunk_size=256, chunk_overlap=32)
    doc = KnowledgeDocument(
        id=uuid.uuid4(),
        knowledge_base_id=kb.id,
        filename="doc.txt",
        source_type="upload",
        content="content",
        status="pending",
        chunk_count=4,
    )
    session = _Session(doc, kb)
    provider = _Provider(None, _status_error(401, {"code": "invalid_token"}))
    monkeypatch.setattr(document_processor, "async_session", lambda: session)
    monkeypatch.setattr(document_processor, "chunk_text", lambda *_a, **_k: [f"chunk number {i}" for i in range(6)])
    monkeypatch.setattr(document_processor, "log_kb_activity", AsyncMock())
    monkeypatch.setattr(document_processor, "embedding_config_moved", AsyncMock(return_value=False))
    monkeypatch.setattr("app.llm.router.get_embedding_provider", AsyncMock(return_value=(provider, "m", uuid.uuid4())))

    assert await document_processor._process_document_impl(str(doc.id)) == 0

    assert doc.status == "error"
    assert doc.chunk_count == 4
    assert doc.embedding_next_retry_at is not None
    assert session.added == []
    # The first failed batch ends the run.
    assert len(provider.batches) == 2
