"""The embedded chat follows its conversation like the web chat (#5560).

``GET /api/v1/platform/chat/conversations/{id}/events`` serves the per-user
token OpenCTI, OpenAEV and OpenCRQ mint the web chat's events stream, and a
platform send that names its client (``X-Chat-Client-Id``) fans its turn out
to the conversation's other clients. Pinned here:

* a platform-token caller opens the events stream of its own conversation and
  gets the snapshot replay of a running turn, then its frames, each naming
  the turn (``turn_id``);
* another user's conversation answers 404;
* a turn sent through ``POST /api/v1/platform/chat/messages`` reaches a second
  client of the conversation, never the client that sent it, and every frame
  of its own stream names the turn;
* the events route is drained like the web chat's (a long-lived stream).
"""

from __future__ import annotations

import asyncio
import json
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from app.api.v1 import chat_web_stream
from app.api.v1 import platform as platform_api
from app.services import chat_turn_guard, chat_turn_stream
from app.services.chat_turn_stream import (TurnPublisher, public_turn_id,
                                           relay_turn_frames)
from app.services.platform_chat_fanout import (PlatformTurnFanout,
                                               request_client_id)
from fastapi import HTTPException
from tests.test_chat_turn_fanout import (  # noqa: F401 - fixtures are imported under their own names
    CONV, _wait_until, fanout_redis)


def _db_returning(conversation):
    return SimpleNamespace(execute=AsyncMock(return_value=SimpleNamespace(scalar_one_or_none=lambda: conversation)))


def _platform_user(user_id=None):
    # A platform token, never a web session: the stream is not session-checked.
    return SimpleNamespace(id=user_id or uuid.uuid4(), web_session=None)


async def _read_frames(response, until, timeout: float = 5.0) -> list[dict]:
    frames: list[dict] = []

    async def _read() -> None:
        async for chunk in response.body_iterator:
            text = chunk.decode() if isinstance(chunk, bytes) else chunk
            if text.startswith("data: "):
                frames.append(json.loads(text[len("data: ") :]))
                if until(frames):
                    return

    await asyncio.wait_for(_read(), timeout)
    await response.body_iterator.aclose()
    return frames


@pytest.fixture
def quiet_stream(monkeypatch):
    monkeypatch.setattr(chat_web_stream, "release_db_connection_before_loop", AsyncMock())


# ── The route ─────────────────────────────────────────────────────────────


async def test_a_platform_token_replays_the_running_turn_then_its_frames(
    fanout_redis,  # noqa: F811
    quiet_stream,
):
    user = _platform_user()
    conversation = SimpleNamespace(id=uuid.UUID(CONV), user_id=user.id)
    token = await chat_turn_guard.acquire_turn(CONV)
    owner = TurnPublisher(CONV, token, origin="another-panel")
    owner.start()
    owner.offer({"type": "stream", "content": "partial"})
    await _wait_until(lambda: any(f["type"] == "stream" for f in fanout_redis.frames()))
    try:
        response = await platform_api.stream_platform_chat_events(
            CONV,
            SimpleNamespace(headers={}),
            client_id="panel-2",
            db=_db_returning(conversation),
            user=user,
        )

        async def _more_later() -> None:
            await asyncio.sleep(0.2)
            owner.offer({"type": "stream", "content": " more"})

        later = asyncio.create_task(_more_later())
        frames = await _read_frames(response, lambda fs: any(f.get("content") == " more" for f in fs))
        await later
    finally:
        await owner.aclose()
    # The snapshot replay first, then the live frame, every one naming the turn.
    assert frames[0]["resumed"] is True
    assert any(f.get("content") == " more" and not f.get("resumed") for f in frames)
    assert {f["turn_id"] for f in frames} == {public_turn_id(token)}


async def test_another_users_conversation_answers_404(quiet_stream):
    db = _db_returning(None)
    with pytest.raises(HTTPException) as refused:
        await platform_api.stream_platform_chat_events(
            CONV, SimpleNamespace(headers={}), client_id="panel", db=db, user=_platform_user()
        )
    assert refused.value.status_code == 404


def test_the_platform_events_route_is_a_long_lived_stream():
    path = f"/api/v1/platform/chat/conversations/{CONV}/events"
    assert chat_web_stream.is_long_lived_stream("GET", path)
    assert chat_web_stream.is_long_lived_stream("GET", f"/api/v1/web/chat/conversations/{CONV}/events")
    assert chat_web_stream.is_long_lived_stream("POST", "/api/v1/web/chat/messages")
    # The embedded chat's send keeps its own stream rules.
    assert not chat_web_stream.is_long_lived_stream("POST", "/api/v1/platform/chat/messages")
    assert not chat_web_stream.is_long_lived_stream("GET", f"/api/v1/platform/chat/conversations/{CONV}/messages")


# ── The platform send's fan-out ───────────────────────────────────────────


def test_a_send_names_its_client_only_with_a_usable_id():
    assert request_client_id(" panel-1 ") == "panel-1"
    assert request_client_id(None) is None
    assert request_client_id("") is None
    assert request_client_id("x" * 129) is None
    assert request_client_id("bad\nid") is None


async def test_a_platform_turn_reaches_a_second_client_never_its_sender(fanout_redis):  # noqa: F811
    sender_sent: list[dict] = []
    viewer_sent: list[dict] = []

    async def _to(sink):
        async def _send(frame: dict) -> bool:
            sink.append(frame)
            return True

        return _send

    sender = asyncio.create_task(relay_turn_frames(CONV, origin="panel-1", send=await _to(sender_sent)))
    viewer = asyncio.create_task(relay_turn_frames(CONV, origin="panel-2", send=await _to(viewer_sent)))
    await asyncio.sleep(0.05)
    fanout = PlatformTurnFanout(CONV, "panel-1")
    try:
        started = await fanout.open()
        assert started is not None and started["type"] == "turn_started"
        turn_id = started["turn_id"]
        # The lock is the turn's: a web send folds into it rather than racing it.
        assert await chat_turn_guard.is_turn_active(CONV)
        queue = fanout.queue()
        await queue.put({"type": "status", "status": "tool_start", "tools": ["search"]})
        await queue.put({"type": "stream", "content": "answer"})
        written = fanout.named(await queue.get())
        assert written["turn_id"] == turn_id
        fanout.offer({"type": "done", "content": "answer", "message_id": "m-1"})
        await _wait_until(lambda: any(f["type"] == "done" for f in viewer_sent))
    finally:
        await fanout.close()
        for task in (sender, viewer):
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
    assert [f["type"] for f in viewer_sent if f["type"] != "thinking"] == ["status", "stream", "done"]
    assert {f["turn_id"] for f in viewer_sent} == {turn_id}
    # Never back to the panel that sent it.
    assert sender_sent == []
    # The turn gave the lock back.
    assert not await chat_turn_guard.is_turn_active(CONV)


async def test_the_platform_send_route_fans_its_turn_out_to_another_client(
    monkeypatch,
    fanout_redis,  # noqa: F811
):
    """``POST /api/v1/platform/chat/messages`` with ``X-Chat-Client-Id``: the real route, the real relay."""
    from starlette.requests import Request

    conversation = SimpleNamespace(
        id=uuid.UUID(CONV), user_id=uuid.uuid4(), channel="api", title="Platform chat", agent_id=None
    )

    async def _resolve(_db, _slug):
        return SimpleNamespace(id=uuid.uuid4(), name="Agent", config={})

    async def _store(_db, _conv_id, role, content, channel, metadata_json=None):
        return SimpleNamespace(id=uuid.uuid4(), metadata_json=metadata_json, role=role)

    async def _history(_db, _conv_id):
        return []

    async def _none(*_args, **_kwargs):
        return None

    async def _run_agent_chat(_db, _uid, _agent, _history, _message, conversation_id, **kwargs):
        await kwargs["on_token"]("the answer")
        return ("the answer", None)

    async def _collect(_db, _ctx, _initial, **_kwargs):
        return ([], [])

    monkeypatch.setattr(platform_api, "_resolve_platform_agent", _resolve)
    monkeypatch.setattr("app.channels.router.store_message", _store)
    monkeypatch.setattr("app.channels.router.get_conversation_history", _history)
    monkeypatch.setattr("app.services.quota.check_agentic_quota", _none)
    monkeypatch.setattr("app.services.agent_chat.run_agent_chat", _run_agent_chat)
    monkeypatch.setattr("app.services.channel_continuation.platform_chat_refusal", _none)
    monkeypatch.setattr(platform_api, "_collect_generated_attachments", _collect)

    class _DB:
        async def execute(self, *_args, **_kwargs):
            return SimpleNamespace(scalar_one_or_none=lambda: conversation)

        def add(self, _obj):
            return None

        async def flush(self):
            return None

        async def commit(self):
            return None

    viewer_sent: list[dict] = []
    sender_sent: list[dict] = []

    def _sink(store):
        async def _send(frame: dict) -> bool:
            store.append(frame)
            return True

        return _send

    viewer = asyncio.create_task(relay_turn_frames(CONV, origin="panel-2", send=_sink(viewer_sent)))
    sender = asyncio.create_task(relay_turn_frames(CONV, origin="panel-1", send=_sink(sender_sent)))
    await asyncio.sleep(0.05)
    request = Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/api/v1/platform/chat/messages",
            "headers": [(b"x-chat-client-id", b"panel-1")],
            "query_string": b"",
        }
    )
    try:
        response = await platform_api.send_platform_chat_message(
            platform_api.PlatformChatRequest(content="a question", agent_slug="agent", conversation_id=CONV),
            request=request,
            db=_DB(),
            user=SimpleNamespace(id=conversation.user_id, email="u@example.com"),
        )
        written = [
            json.loads(chunk[len("data: ") :])
            async for chunk in response.body_iterator
            if isinstance(chunk, str) and chunk.startswith("data: ")
        ]
        await _wait_until(lambda: any(f["type"] == "done" for f in viewer_sent))
    finally:
        for task in (viewer, sender):
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
    # The send stream opens with the turn and names it on every turn frame.
    assert written[0]["type"] == "turn_started"
    turn_id = written[0]["turn_id"]
    assert all(f["turn_id"] == turn_id for f in written if f["type"] in chat_turn_stream.TURN_FRAME_TYPES)
    assert written[-1]["type"] == "done"
    # A second client follows it to its end; the sender never gets it back.
    assert any(f["type"] == "stream" and f["content"] == "the answer" for f in viewer_sent)
    assert viewer_sent[-1]["type"] == "done" and viewer_sent[-1]["turn_id"] == turn_id
    assert sender_sent == []
    assert not await chat_turn_guard.is_turn_active(CONV)


async def test_the_sent_message_reaches_the_viewers_before_its_answer(
    monkeypatch,
    fanout_redis,  # noqa: F811
):
    """The stored user message is a ``user_message`` frame for the other clients, never the sender."""
    monkeypatch.setattr(chat_turn_stream, "_user_message_serializer", lambda message: {"id": message.id})
    viewer_sent: list[dict] = []
    sender_sent: list[dict] = []

    def _sink(store):
        async def _send(frame: dict) -> bool:
            store.append(frame)
            return True

        return _send

    viewer = asyncio.create_task(relay_turn_frames(CONV, origin="panel-2", send=_sink(viewer_sent)))
    sender = asyncio.create_task(relay_turn_frames(CONV, origin="panel-1", send=_sink(sender_sent)))
    await asyncio.sleep(0.05)
    try:
        PlatformTurnFanout(CONV, None).publish_user_message(SimpleNamespace(id="m-0"))
        PlatformTurnFanout(CONV, "panel-1").publish_user_message(SimpleNamespace(id="m-1"))
        await _wait_until(lambda: any(f["type"] == "user_message" for f in viewer_sent))
    finally:
        for task in (viewer, sender):
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
    # Only the send that names its client publishes, and only to the others.
    assert [f["message"]["id"] for f in viewer_sent if f["type"] == "user_message"] == ["m-1"]
    assert sender_sent == []


async def test_a_send_without_a_client_id_is_not_fanned_out(fanout_redis):  # noqa: F811
    fanout = PlatformTurnFanout(CONV, None)
    assert await fanout.open() is None
    assert not await chat_turn_guard.is_turn_active(CONV)
    frame = {"type": "stream", "content": "x"}
    assert fanout.named(frame) == frame
    await fanout.close()


async def test_a_send_that_finds_the_turn_taken_keeps_its_own_stream(fanout_redis):  # noqa: F811
    token = await chat_turn_guard.acquire_turn(CONV)
    try:
        fanout = PlatformTurnFanout(CONV, "panel-1")
        assert await fanout.open() is None
        await fanout.close()
        # The other turn's lock is untouched.
        assert await chat_turn_guard.is_turn_active(CONV)
    finally:
        await chat_turn_guard.release_turn(CONV, token)


async def test_a_turn_whose_stream_never_ended_tells_its_viewers(fanout_redis):  # noqa: F811
    viewer_sent: list[dict] = []

    async def _send(frame: dict) -> bool:
        viewer_sent.append(frame)
        return True

    viewer = asyncio.create_task(relay_turn_frames(CONV, origin="panel-2", send=_send))
    await asyncio.sleep(0.05)
    fanout = PlatformTurnFanout(CONV, "panel-1")
    try:
        await fanout.open()
        fanout.offer({"type": "stream", "content": "half"})
        await fanout.close()
        await _wait_until(lambda: any(f["type"] == "error" for f in viewer_sent))
    finally:
        viewer.cancel()
        with pytest.raises(asyncio.CancelledError):
            await viewer
    assert viewer_sent[-1]["reason"] == chat_turn_stream.TERMINAL_REASON_INTERRUPTED
