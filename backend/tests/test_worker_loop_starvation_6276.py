# SPDX-License-Identifier: Apache-2.0
"""#6276: CPU and connection work kept off a busy worker's event loop.

1. Knowledge-base chunking (tiktoken) runs in a thread.
2. The LLM SDK clients share one TLS context per process instead of loading the CA bundle per build.
3. The CTEM matcher stack reads no organization profile, is keyed on the software store generation
   (a profile edit keeps it, a store write moves it) and releases its connection between reads.
"""

from __future__ import annotations

import asyncio
import inspect
import threading
import uuid
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from app.llm import http_clients
from app.services import chunking
from app.services.ctem.cases import cases_source as source
from app.services.ctem.cases import stack_matcher
from app.services.inventory import software_store
from app.services.organization import profile as org_context


class _FakeRedis:
    def __init__(self) -> None:
        self.data: dict[str, Any] = {}

    async def get(self, key: str) -> Any:
        return self.data.get(key)

    async def incr(self, key: str) -> int:
        self.data[key] = int(self.data.get(key) or 0) + 1
        return int(self.data[key])


# ── 1. tokenization off the loop ─────────────────────────────────────────────


@pytest.mark.asyncio
async def test_chunk_text_async_runs_off_the_loop_with_the_same_chunks(monkeypatch: pytest.MonkeyPatch) -> None:
    loop_thread = threading.get_ident()
    seen: list[int] = []
    real = chunking.chunk_text

    def spy(text: str, chunk_size: int = 512, chunk_overlap: int = 128) -> list[str]:
        seen.append(threading.get_ident())
        return real(text, chunk_size, chunk_overlap)

    monkeypatch.setattr(chunking, "chunk_text", spy)
    text = "word " * 3000
    chunks = await chunking.chunk_text_async(text, 200, 20)
    assert seen and seen[0] != loop_thread
    assert chunks == real(text, 200, 20)


def test_every_async_caller_chunks_off_the_loop() -> None:
    from app.services import document_processor, learning, workset_read
    from app.services.builtin_tools import kb

    assert "chunk_text_async" in inspect.getsource(kb)
    assert "chunk_text_async" in inspect.getsource(learning)
    assert "asyncio.to_thread(\n                chunk_text," in inspect.getsource(document_processor)
    source_text = inspect.getsource(workset_read)
    assert "= _chunks_of(" not in source_text
    assert source_text.count("asyncio.to_thread(") >= 3


# ── 2. one TLS context for the LLM clients ───────────────────────────────────


def test_llm_providers_share_one_tls_context(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.llm.anthropic_provider import AnthropicProvider
    from app.llm.openai_provider import OpenAIProvider

    builds: list[int] = []
    real = httpx.create_ssl_context

    def counted(*args: Any, **kwargs: Any) -> Any:
        builds.append(1)
        return real(*args, **kwargs)

    monkeypatch.setattr(http_clients, "_context", None)
    monkeypatch.setattr(httpx, "create_ssl_context", counted)
    anthropic_clients = [AnthropicProvider("k1").client, AnthropicProvider("k2").client]
    openai_clients = [OpenAIProvider("k3").client, OpenAIProvider("k4").client]
    assert len(builds) == 1
    assert all(c is not None for c in [*anthropic_clients, *openai_clients])
    assert http_clients.shared_ssl_context() is http_clients.shared_ssl_context()


@pytest.mark.asyncio
async def test_the_tls_context_is_warmed_in_a_thread(monkeypatch: pytest.MonkeyPatch) -> None:
    loop_thread = threading.get_ident()
    seen: list[int] = []

    def build(*_args: Any, **_kwargs: Any) -> Any:
        seen.append(threading.get_ident())
        return object()

    monkeypatch.setattr(http_clients, "_context", None)
    monkeypatch.setattr(httpx, "create_ssl_context", build)
    await http_clients.warm_ssl_context()
    assert seen and seen[0] != loop_thread
    await http_clients.warm_ssl_context()
    assert len(seen) == 1


# ── 3. matcher stack decoupled from the organization profile ─────────────────


@pytest.fixture
def no_profile_read(monkeypatch: pytest.MonkeyPatch) -> uuid.UUID:
    org_id = uuid.uuid4()

    async def refuse(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("the matcher path must not read the organization profile")

    async def primary(_db: Any) -> uuid.UUID:
        return org_id

    from app.services import organizations

    monkeypatch.setattr(org_context, "current_version", refuse)
    monkeypatch.setattr(org_context, "current_profile", refuse)
    monkeypatch.setattr(organizations, "primary_organization_id", primary)
    return org_id


@pytest.mark.asyncio
async def test_the_stack_key_ignores_a_profile_edit_and_moves_with_a_store_write(no_profile_read: uuid.UUID) -> None:
    redis = _FakeRedis()
    before = source._matcher_stack_key(*(await source._matcher_stack_identity(None, redis)))  # type: ignore[arg-type,misc]
    # A profile edit writes nothing the key reads: the key stays.
    assert source._matcher_stack_key(*(await source._matcher_stack_identity(None, redis))) == before  # type: ignore[arg-type,misc]
    # A committed write of the software store (or the inventory rebuild's software sync) moves it.
    await redis.incr(software_store._generation_key(no_profile_read))
    after = source._matcher_stack_key(*(await source._matcher_stack_identity(None, redis)))  # type: ignore[arg-type,misc]
    assert after != before
    assert ":v3:" in after


@pytest.mark.asyncio
async def test_a_store_write_moves_the_generation_at_commit(monkeypatch: pytest.MonkeyPatch) -> None:
    redis = _FakeRedis()
    org_id = uuid.uuid4()

    async def client() -> Any:
        return redis

    import app.core.redis as core_redis

    monkeypatch.setattr(core_redis, "redis_client", client)
    software_store._after_commit(org_id)
    await asyncio.gather(*software_store._generation_bumps)
    assert await software_store.store_generation(redis, org_id) == 1


@pytest.mark.asyncio
async def test_the_stack_build_reads_no_profile_and_releases_between_reads(
    monkeypatch: pytest.MonkeyPatch, no_profile_read: uuid.UUID
) -> None:
    from app.services.ctem.assets import case_versions as cv

    rollbacks: list[int] = []
    db = SimpleNamespace()

    async def rollback() -> None:
        rollbacks.append(1)

    db.rollback = rollback

    async def stack(_db: Any) -> list[dict[str, Any]]:
        return [{"label": "Google Chrome", "versions": []}]

    async def versions(_db: Any, organization_id: Any, _labels: Any, **_kwargs: Any) -> dict[str, Any]:
        assert organization_id == no_profile_read
        return {}

    async def platforms(_db: Any, organization_id: Any, _labels: Any) -> dict[str, Any]:
        assert organization_id == no_profile_read
        return {}

    monkeypatch.setattr(source, "organization_software", stack)
    monkeypatch.setattr(cv, "inventory_versions", versions)
    monkeypatch.setattr(cv, "inventory_platforms", platforms)
    out = await source._compute_matcher_stack(db, release=True)  # type: ignore[arg-type]
    assert [e["label"] for e in out] == ["Google Chrome"]
    assert len(rollbacks) == 4  # after the software read and after each of the three inventory reads
    rollbacks.clear()
    await source._compute_matcher_stack(db)  # type: ignore[arg-type]
    assert rollbacks == []  # a caller's session is never rolled back


@pytest.mark.asyncio
async def test_organization_software_reads_no_profile(
    monkeypatch: pytest.MonkeyPatch, no_profile_read: uuid.UUID
) -> None:
    async def matcher(_db: Any, organization_id: Any, **_kwargs: Any) -> list[dict[str, Any]]:
        assert organization_id == no_profile_read
        return []

    monkeypatch.setattr(software_store, "matcher_software", matcher)
    assert await stack_matcher.organization_software(SimpleNamespace()) == []  # type: ignore[arg-type]
