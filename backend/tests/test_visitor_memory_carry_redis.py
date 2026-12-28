"""The visitor memory carry-over against a real Redis, so its Lua script runs as shipped.

Needs ``REDIS_URL`` to reach a Redis it may write to and skips otherwise.
"""

from __future__ import annotations

import os
import uuid

import pytest

from app.services import user_memory
from tests.test_public_chat_hardening import _FakeDB

pytestmark = pytest.mark.integration


@pytest.fixture
async def real_redis(monkeypatch):
    url = os.environ.get("REDIS_URL", "").strip()
    if not url:
        pytest.skip("REDIS_URL is not set")
    from redis.asyncio import Redis

    client = Redis.from_url(url, decode_responses=True)

    async def _client():
        return client

    monkeypatch.setattr(user_memory, "redis_client", _client)
    yield client
    await client.aclose()


async def test_a_returning_visitor_keeps_memory_and_its_expiry(real_redis):
    agent_id, visitor_id = uuid.uuid4(), str(uuid.uuid4())
    identity = user_memory.visitor_memory_identity(agent_id, visitor_id)
    marker, generation = f"user_memory_carried:{identity}", f"user_mem:generation:{identity}"
    keys = [*user_memory.profile_keys(visitor_id), *user_memory.profile_keys(identity), marker, generation]
    try:
        for summary in ("first", "second"):
            await user_memory.store_user_memory(visitor_id, agent_name="A", summary=summary, agent_id=str(agent_id))
        await real_redis.set(f"user_mem:medium:{visitor_id}", "- Prefers French", ex=1000)

        assert await user_memory.carry_visitor_memory(_FakeDB(), agent_id, visitor_id)
        memory = await user_memory.load_user_memory(identity)

        assert [entry["summary"] for entry in memory["short_term"]] == ["second", "first"]
        assert memory["pending"] == 2
        assert memory["legacy_profile"] == "- Prefers French"
        assert 0 < await real_redis.ttl(f"user_mem:medium:{identity}") <= 1000
        assert not await user_memory.carry_visitor_memory(_FakeDB(), agent_id, visitor_id)

        await user_memory.purge_user_memory(identity)
        await real_redis.delete(generation)
        assert await real_redis.ttl(marker) > 2 * user_memory.MEDIUM_TERM_TTL
        assert not await user_memory.carry_visitor_memory(_FakeDB(), agent_id, visitor_id)
        assert not await real_redis.exists(*user_memory.profile_keys(identity))
    finally:
        await real_redis.delete(*keys)
