"""A memory search whose query cannot be embedded is a failed search.

It used to read as an empty memory ("No relevant memories found."), so an agent
could repeat work it had recorded. The provider is faked at its ``embed`` call
(or at its lookup), and everything above it is the real code.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from app.llm import router
from app.llm.provider_access import ProviderNotUsableError
from app.services import persistent_memory as pm
from app.services.builtin_tools import build_memory_search_tool
from app.tools.base import ToolCall

AGENT_ID = "00000000-0000-0000-0000-000000000001"
USER_ID = "00000000-0000-0000-0000-000000000099"
_PROVIDER_ERROR = "Error code: 502 - provider acme unavailable (circuit open)"
_NOTHING_FOUND = "No relevant memories found."

_FAILING_EMBEDS = [
    pytest.param(AsyncMock(side_effect=RuntimeError(_PROVIDER_ERROR)), id="raises"),
    pytest.param(AsyncMock(return_value=[]), id="empty-vector"),
    pytest.param(AsyncMock(return_value=[0.0] * 8), id="zero-norm-vector"),
]


class _Db:
    """A session, and its own context manager, answering every read with *rows*."""

    def __init__(self, rows=()) -> None:
        self.rows = list(rows)

    async def commit(self) -> None:
        """The route commits the audit row of an administrator's read before it answers."""

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc):
        return False

    async def execute(self, _statement):
        return SimpleNamespace(all=lambda: self.rows)


def _embed_with(monkeypatch, embed) -> None:
    lookup = AsyncMock(return_value=(SimpleNamespace(embed=embed), "m", None))
    monkeypatch.setattr(router, "get_embedding_provider", lookup)


async def _search(monkeypatch):
    monkeypatch.setattr("app.core.database.async_session", _Db)
    _definitions, executor = build_memory_search_tool(AGENT_ID, USER_ID)
    return await executor.execute_tool(ToolCall(id="c1", name="search_memory", arguments={"query": "q"}))


def _assert_says_the_search_failed(result) -> None:
    assert result.is_error
    assert _NOTHING_FOUND not in result.content
    assert "the memory was not searched. Try again later." in result.content
    assert "does not mean that nothing is stored" in result.content
    assert "acme" not in result.content


@pytest.mark.parametrize("embed", _FAILING_EMBEDS)
async def test_the_tool_says_the_search_failed(monkeypatch, embed):
    _embed_with(monkeypatch, embed)
    _assert_says_the_search_failed(await _search(monkeypatch))


async def test_the_tool_says_the_search_failed_when_no_provider_resolves(monkeypatch):
    monkeypatch.setattr(router, "get_embedding_provider", AsyncMock(side_effect=RuntimeError(_PROVIDER_ERROR)))
    _assert_says_the_search_failed(await _search(monkeypatch))


async def test_a_search_that_ran_and_matched_nothing_still_says_so(monkeypatch):
    _embed_with(monkeypatch, AsyncMock(return_value=[0.1] * 8))
    result = await _search(monkeypatch)
    assert result.content == _NOTHING_FOUND
    assert not result.is_error


async def test_a_refusal_keeps_its_own_text(monkeypatch):
    refusal = "Embedding is not available to your account."
    _embed_with(monkeypatch, AsyncMock(side_effect=ProviderNotUsableError(refusal)))
    assert (await _search(monkeypatch)).content == refusal


async def test_the_endpoint_returns_the_text_matches_and_says_so(monkeypatch):
    from fastapi import Response

    from app.api.v1 import agent_memory

    agent = SimpleNamespace(id=uuid.UUID(AGENT_ID))
    hit = SimpleNamespace(
        id=uuid.uuid4(),
        content="Samuel prefers YAML",
        memory_type="fact",
        source="chat",
        created_at=datetime(2026, 12, 22, tzinfo=UTC),
        subject_key=None,
        superseded_by_id=None,
    )
    _embed_with(monkeypatch, AsyncMock(side_effect=RuntimeError(_PROVIDER_ERROR)))
    monkeypatch.setattr(agent_memory, "get_user_agent", AsyncMock(return_value=agent))
    monkeypatch.setattr(agent_memory, "_is_memory_restricted", lambda *_args: False)
    response = Response()

    results = await agent_memory.search_agent_memory(
        agent_id=AGENT_ID,
        response=response,
        request=None,  # type: ignore[arg-type]
        query="Samuel",
        user=SimpleNamespace(id=uuid.UUID(USER_ID), is_admin=False),
        db=_Db([(hit, False)]),
        limit=10,
        _ai_gate=None,
    )

    assert [(r["id"], r["match_type"]) for r in results] == [(str(hit.id), "text")]
    said = response.headers["X-Semantic-Search-Unavailable"]
    assert "Try again later." in said
    assert "acme" not in said
    assert "X-Semantic-Search-Refused" not in response.headers


async def test_a_write_still_stores_the_entry_without_a_vector(monkeypatch):
    _embed_with(monkeypatch, AsyncMock(side_effect=RuntimeError(_PROVIDER_ERROR)))
    db = SimpleNamespace(add=Mock(), flush=AsyncMock(), execute=AsyncMock())

    entry = await pm.persist_memory(db, agent_id=AGENT_ID, content="durable fact", memory_type="fact")

    db.add.assert_called_once_with(entry)
    assert entry.embedding is None
