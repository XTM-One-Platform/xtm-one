"""A ``wait: false`` platform chat call survives anything that cuts a long request (#4705).

An ingress controller reloading its configuration drops the connections of its
old workers after its worker shutdown timeout (240 s by default): a long
synchronous ``stream: false`` call then loses its answer while the turn runs
on. With ``wait: false`` the route answers 202 with a turn id at once, the
turn runs off the request, and ``GET /chat/turns/{turn_id}`` answers it to its
caller only, with the status and body the synchronous call would have had.
"""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from starlette.requests import Request

from app.api.v1 import platform as platform_api
from app.services import chat_detached_turns


class _FakeRedis:
    def __init__(self) -> None:
        self.values: dict[str, str] = {}

    async def set(self, key: str, value: str, ex: int | None = None) -> None:
        self.values[key] = value

    async def get(self, key: str) -> str | None:
        return self.values.get(key)


class _BrokenRedis:
    async def set(self, key: str, value: str, ex: int | None = None) -> None:
        raise ConnectionError("redis is down")

    async def get(self, key: str) -> str | None:
        raise ConnectionError("redis is down")


class _DB:
    def __init__(self) -> None:
        self.objects: list = []

    def add(self, obj):
        self.objects.append(obj)

    async def flush(self):
        for obj in self.objects:
            if getattr(obj, "id", None) is None:
                obj.id = uuid.uuid4()

    async def commit(self):
        return None


def _request() -> Request:
    return Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/api/v1/platform/chat/messages",
            "headers": [(b"x-platform-product", b"opencti")],
            "query_string": b"",
        }
    )


def _patch_turn(monkeypatch, redis, *, answer_gate: asyncio.Event | None = None) -> dict:
    """The route's collaborators faked; returns what the turn saw."""
    seen: dict = {"runs": 0}
    agent = SimpleNamespace(id=uuid.uuid4(), name="Transformer", config={}, slug="cti-stix-transformer")
    seen["agent"] = agent

    async def _redis_client():
        return redis

    async def _resolve(_db, _slug):
        return agent

    async def _store_message(_db, _conv_id, role, content, channel, metadata_json=None):
        return SimpleNamespace(id=uuid.uuid4(), metadata_json=metadata_json, role=role)

    async def _history(_db, _conv_id):
        return []

    async def _quota(_db, _user_id):
        return None

    async def _run_agent_chat(db, _uid, agent_arg, _history, content, conversation_id, **kwargs):
        seen["runs"] += 1
        seen["db"] = db
        seen["agent_arg"] = agent_arg
        if answer_gate is not None:
            await answer_gate.wait()
        return ("the answer to: " + content, None)

    async def _collect(_db, _ctx, _initial, **_kwargs):
        return ([], [])

    async def _link(_db, attachment_rows, *, conversation_id, message_id):
        return attachment_rows

    monkeypatch.setattr("app.core.redis.redis_client", _redis_client)
    monkeypatch.setattr(platform_api, "_resolve_platform_agent", _resolve)
    monkeypatch.setattr("app.channels.router.store_message", _store_message)
    monkeypatch.setattr("app.channels.router.get_conversation_history", _history)
    monkeypatch.setattr("app.services.quota.check_agentic_quota", _quota)
    monkeypatch.setattr("app.services.agent_chat.run_agent_chat", _run_agent_chat)
    monkeypatch.setattr(platform_api, "_collect_generated_attachments", _collect)
    monkeypatch.setattr(platform_api, "_link_generated_attachments", _link)
    return seen


def _patch_turn_session(monkeypatch, user, agent) -> list:
    """The detached turn's own session: it reads the conversation, the agent and the user."""
    sessions: list = []

    class _TurnSession(_DB):
        async def __aenter__(self):
            sessions.append(self)
            return self

        async def __aexit__(self, *_exc):
            return None

        async def get(self, model, key):
            name = model.__name__
            if name == "Conversation":
                return SimpleNamespace(
                    id=key, agent_id=agent.id, transfer_source_agent_id=None, title="t", channel="api"
                )
            if name == "Agent":
                return agent if key == agent.id else None
            if name == "User":
                return user if key == user.id else None
            return None

    monkeypatch.setattr("app.core.database.async_session", _TurnSession)
    return sessions


async def _send(user, *, wait: bool):
    return await platform_api.send_platform_chat_message(
        platform_api.PlatformChatRequest(
            content="Summarise.", agent_slug="cti-stix-transformer", stream=False, wait=wait
        ),
        request=_request(),
        db=_DB(),  # type: ignore[arg-type]
        user=user,  # type: ignore[arg-type]
    )


async def _settle() -> None:
    while chat_detached_turns._tasks:
        await asyncio.gather(*list(chat_detached_turns._tasks))


@pytest.mark.asyncio
async def test_a_detached_turn_answers_202_then_its_poll_returns_the_answer(monkeypatch):
    redis = _FakeRedis()
    gate = asyncio.Event()
    seen = _patch_turn(monkeypatch, redis, answer_gate=gate)
    user = SimpleNamespace(id=uuid.uuid4(), email="u@example.com", preferred_language=None)
    sessions = _patch_turn_session(monkeypatch, user, seen["agent"])

    started = await _send(user, wait=False)

    # Answered at once, before the turn's answer exists.
    assert started.status_code == 202
    body = json.loads(bytes(started.body))
    turn_id = body["turn_id"]
    assert body["status"] == "running"
    assert body["poll"] == f"/api/v1/platform/chat/turns/{turn_id}"
    assert started.headers["location"] == body["poll"]

    # A poll while it runs: still 202.
    await asyncio.sleep(0)
    running = await platform_api.get_platform_chat_turn(turn_id, user=user)  # type: ignore[arg-type]
    assert running.status_code == 202

    gate.set()
    await _settle()

    # The turn ran once, on its own session, not the request's.
    assert seen["runs"] == 1
    assert sessions and seen["db"] is sessions[0]
    assert seen["agent_arg"] is seen["agent"]

    done = await platform_api.get_platform_chat_turn(turn_id, user=user)  # type: ignore[arg-type]
    assert done.status_code == 200
    answer = json.loads(bytes(done.body))
    assert answer["content"] == "the answer to: Summarise."
    assert answer["conversation_id"] == body["conversation_id"]

    # Another account never reads it.
    with pytest.raises(HTTPException) as refused:
        await platform_api.get_platform_chat_turn(turn_id, user=SimpleNamespace(id=uuid.uuid4()))  # type: ignore[arg-type]
    assert refused.value.status_code == 404


@pytest.mark.asyncio
async def test_a_turn_whose_process_stopped_is_a_retryable_restart(monkeypatch):
    redis = _FakeRedis()
    user = SimpleNamespace(id=uuid.uuid4())
    turn_id = str(uuid.uuid4())
    monkeypatch.setattr("app.core.redis.redis_client", lambda: _awaitable(redis))
    redis.values[f"chat:detached:{turn_id}"] = json.dumps(
        {
            "turn_id": turn_id,
            "user_id": str(user.id),
            "conversation_id": str(uuid.uuid4()),
            "state": "running",
            "started_at": time.time() - 600,
            "alive_until": time.time() - 1,
        }
    )

    lost = await platform_api.get_platform_chat_turn(turn_id, user=user)  # type: ignore[arg-type]

    assert lost.status_code == 503
    assert lost.headers["retry-after"] == str(platform_api.PLATFORM_CHAT_RESTART_RETRY_AFTER_SECONDS)
    payload = json.loads(bytes(lost.body))
    assert payload["error_type"] == platform_api.PLATFORM_CHAT_PLATFORM_RESTARTING
    assert payload["retryable"] is True


@pytest.mark.asyncio
async def test_an_unknown_or_malformed_turn_is_not_found(monkeypatch):
    monkeypatch.setattr("app.core.redis.redis_client", lambda: _awaitable(_FakeRedis()))
    user = SimpleNamespace(id=uuid.uuid4())
    for turn_id in (str(uuid.uuid4()), "not-a-turn"):
        with pytest.raises(HTTPException) as refused:
            await platform_api.get_platform_chat_turn(turn_id, user=user)  # type: ignore[arg-type]
        assert refused.value.status_code == 404


@pytest.mark.asyncio
async def test_without_its_record_the_turn_is_answered_on_the_request(monkeypatch):
    seen = _patch_turn(monkeypatch, _BrokenRedis())
    user = SimpleNamespace(id=uuid.uuid4(), email="u@example.com", preferred_language=None)

    answered = await _send(user, wait=False)

    # No 202 the caller could never poll: the synchronous answer instead.
    assert isinstance(answered, dict)
    assert answered["content"] == "the answer to: Summarise."
    assert seen["runs"] == 1
    assert not chat_detached_turns._tasks


@pytest.mark.asyncio
async def test_wait_stays_the_default(monkeypatch):
    seen = _patch_turn(monkeypatch, _FakeRedis())
    user = SimpleNamespace(id=uuid.uuid4(), email="u@example.com", preferred_language=None)

    answered = await _send(user, wait=True)

    assert isinstance(answered, dict)
    assert answered["content"] == "the answer to: Summarise."
    assert seen["runs"] == 1
    assert platform_api.PlatformChatRequest(content="x").wait is True


async def _awaitable(value):
    return value
