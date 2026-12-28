"""A public widget visitor has a memory of its own with each agent.

A widget turn reads, writes and consolidates the visitor's memory under
``user_memory.visitor_memory_identity``, and a visitor who came before that
identity existed keeps the memory they had.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from datetime import UTC, datetime

import pytest

from app.api.v1.public_chat import _run_public_agent_chat
from app.services import user_memory
from app.services.user_memory import carry_visitor_memory, load_user_memory, visitor_memory_identity
from app.services.user_memory_entries import new_entry
from tests.memory_redis_double import MemoryRedis, use_memory_redis
from tests.test_public_chat_hardening import _FakeDB, _make_public_agent, _patch_chat_pipeline


@pytest.fixture
def memory_calls(monkeypatch):
    calls: dict[str, list[str]] = {"load": [], "store": [], "consolidate": []}

    async def fake_load(identity):
        calls["load"].append(identity)
        return {}

    async def fake_store(identity, **kwargs):
        calls["store"].append(identity)
        return 6  # enough interactions to consolidate

    async def fake_consolidate(identity, llm, model=None):
        calls["consolidate"].append(identity)

    async def fake_carry(db, agent_id, visitor_id):
        return False

    monkeypatch.setattr(user_memory, "carry_visitor_memory", fake_carry)
    monkeypatch.setattr(user_memory, "load_user_memory", fake_load)
    monkeypatch.setattr(user_memory, "store_user_memory", fake_store)
    monkeypatch.setattr(user_memory, "consolidate_user_memory", fake_consolidate)
    return calls


async def _turn(agent, visitor_id: str) -> None:
    await _run_public_agent_chat(_FakeDB(), agent, [], "hello", visitor_id=visitor_id)
    await asyncio.sleep(0)  # let the consolidation task run


async def test_widget_turn_uses_only_its_visitor_identity(monkeypatch, memory_calls):
    _patch_chat_pipeline(monkeypatch)
    agent = _make_public_agent()
    visitor_id = str(uuid.uuid4())

    await _turn(agent, visitor_id)

    expected = visitor_memory_identity(agent.id, visitor_id)
    assert memory_calls == {"load": [expected], "store": [expected], "consolidate": [expected]}
    assert visitor_id not in expected


async def test_returning_visitor_keeps_its_memory_with_the_same_agent(monkeypatch, memory_calls):
    _patch_chat_pipeline(monkeypatch)
    agent = _make_public_agent()
    visitor_id = str(uuid.uuid4())

    await _turn(agent, visitor_id)
    await _turn(agent, visitor_id)

    assert len(set(memory_calls["load"] + memory_calls["store"])) == 1


async def test_agents_do_not_share_a_visitor_memory(monkeypatch, memory_calls):
    _patch_chat_pipeline(monkeypatch)
    visitor_id = str(uuid.uuid4())

    await _turn(_make_public_agent(), visitor_id)
    await _turn(_make_public_agent(), visitor_id)

    assert len(set(memory_calls["load"])) == 2
    assert len(set(memory_calls["store"])) == 2


def _seed(redis: MemoryRedis, visitor_id: str, agent_id, other_agent_id) -> None:
    now = datetime.now(UTC)
    entries = [
        new_entry("The visitor prefers French.", now=now),
        new_entry("Asked for a quote.", now=now, owner_agent_id=str(agent_id)),
        new_entry("Another agent's note.", now=now, owner_agent_id=str(other_agent_id)),
    ]
    redis.data[f"user_mem:entries:{visitor_id}"] = json.dumps([entry.to_dict() for entry in entries])
    redis.data[f"user_mem:recent:{visitor_id}"] = [
        json.dumps({"agent_id": str(owner), "summary": summary, "timestamp": now.isoformat()})
        for owner, summary in ((agent_id, "newest"), (other_agent_id, "elsewhere"), (agent_id, "older"))
    ]
    redis.data[f"user_mem:counter:{visitor_id}"] = "2"


async def test_a_returning_visitor_finds_the_memory_they_had(monkeypatch):
    redis = MemoryRedis()
    use_memory_redis(monkeypatch, redis)
    agent_id, visitor_id = uuid.uuid4(), str(uuid.uuid4())
    _seed(redis, visitor_id, agent_id, uuid.uuid4())

    assert await carry_visitor_memory(_FakeDB(), agent_id, visitor_id)
    memory = await load_user_memory(visitor_memory_identity(agent_id, visitor_id))

    assert [entry["text"] for entry in memory["entries"]] == ["The visitor prefers French.", "Asked for a quote."]
    assert [entry["summary"] for entry in memory["short_term"]] == ["newest", "older"]
    assert memory["pending"] == 1
    assert not await carry_visitor_memory(_FakeDB(), agent_id, visitor_id)


async def test_a_free_text_visitor_profile_is_kept(monkeypatch):
    redis = MemoryRedis()
    use_memory_redis(monkeypatch, redis)
    agent_id, visitor_id = uuid.uuid4(), "visitor-from-an-embedder"
    redis.data[f"user_mem:medium:{visitor_id}"] = "- Prefers French"

    assert await carry_visitor_memory(_FakeDB(), agent_id, visitor_id)
    memory = await load_user_memory(visitor_memory_identity(agent_id, visitor_id))

    assert memory["legacy_profile"] == "- Prefers French"


@pytest.mark.parametrize("spelling", [str, lambda user_id: user_id.hex, lambda user_id: str(user_id).upper()])
async def test_an_account_id_carries_nothing(monkeypatch, spelling):
    redis = MemoryRedis()
    use_memory_redis(monkeypatch, redis)
    agent_id, user_id = uuid.uuid4(), uuid.uuid4()
    _seed(redis, spelling(user_id), agent_id, uuid.uuid4())
    before = dict(redis.data)

    assert not await carry_visitor_memory(_FakeDB({"User": [user_id]}), agent_id, spelling(user_id))
    assert redis.data == before


@pytest.mark.parametrize("carried_first", [True, False])
async def test_a_purged_visitor_memory_stays_purged(monkeypatch, carried_first):
    redis = MemoryRedis()
    use_memory_redis(monkeypatch, redis)
    agent_id, visitor_id = uuid.uuid4(), str(uuid.uuid4())
    _seed(redis, visitor_id, agent_id, uuid.uuid4())
    identity = visitor_memory_identity(agent_id, visitor_id)
    if carried_first:
        assert await carry_visitor_memory(_FakeDB(), agent_id, visitor_id)
    await user_memory.purge_user_memory(identity)
    # The purge generation expires after a day, long before the source does.
    del redis.data[f"user_mem:generation:{identity}"]

    assert not await carry_visitor_memory(_FakeDB(), agent_id, visitor_id)
    assert not (await load_user_memory(identity))["entries"]


def test_visitor_memory_identity_is_namespaced():
    agent_id = uuid.uuid4()
    identity = visitor_memory_identity(agent_id, "user_mem:medium:x")

    assert identity.startswith(f"visitor:{agent_id}:")
    assert ":" not in identity.removeprefix(f"visitor:{agent_id}:")
    assert identity != visitor_memory_identity(agent_id, "other")
