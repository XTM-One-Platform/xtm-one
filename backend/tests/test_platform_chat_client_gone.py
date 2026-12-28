"""An embedded chat turn and the client that sent it (#7111).

``POST /api/v1/platform/chat/messages`` runs its turn on the web chat's
detached transport. Pinned here, on the real route and the real relay, with the
client going away as the ASGI server says it (``http.disconnect``):

* a client that stops its turns through ``/chat/messages/cancel``
  (``supports_cancel``) and names itself leaves its turn running: the answer is
  stored, and a client that opens the events stream gets the rest and the end;
* any other client stops its turn by leaving, as before, and the conversation
  now keeps a reply that says so;
* the Stop route ends the turn, with its client there or gone, on this process
  or through Redis;
* the graceful drain queues a detached turn once and stores no second reply; a
  cut nothing resumes stores what the turn did.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from starlette.requests import Request

from app.api.v1 import platform as platform_api
from app.core.utils import GRACEFUL_SHUTDOWN_CANCEL_HINT
from app.services import chat_turn_guard, chat_web_transport
from app.services.chat_turn_stream import relay_turn_frames
from app.tools.agent_loop import _CANCELLED_MESSAGE
from tests.test_chat_turn_fanout import (  # noqa: F401 - the fixture is imported under its own name
    CONV,
    _wait_until,
    fanout_redis,
)

DRAIN = f"Task cancelled, {GRACEFUL_SHUTDOWN_CANCEL_HINT}"


class _Client:
    """The ASGI side of one send: what it was written, and when it leaves."""

    def __init__(self) -> None:
        self.gone = asyncio.Event()
        self.stuck: asyncio.Event | None = None
        self.messages: list[dict] = []

    async def receive(self) -> dict:
        await self.gone.wait()
        return {"type": "http.disconnect"}

    async def send(self, message: dict) -> None:
        if self.stuck is not None and message.get("body"):
            self.stuck.set()
            await asyncio.Event().wait()
        # uvicorn drops what is written after a disconnect.
        if not self.gone.is_set():
            self.messages.append(message)

    @property
    def frames(self) -> list[dict]:
        text = b"".join(m.get("body", b"") for m in self.messages).decode()
        return [json.loads(line[len("data: ") :]) for line in text.split("\n") if line.startswith("data: ")]

    @property
    def completed(self) -> bool:
        return self.messages[-1] == {"type": "http.response.body", "body": b"", "more_body": False}


class _DB:
    def __init__(self, conversation) -> None:
        self._conversation = conversation

    async def execute(self, *_args, **_kwargs):
        return SimpleNamespace(scalar_one_or_none=lambda: self._conversation)

    async def flush(self):
        return None

    async def commit(self):
        return None


@pytest.fixture
def chat(monkeypatch, fanout_redis):  # noqa: F811
    """The route's collaborators, and a turn that writes, waits, then answers."""
    conversation = SimpleNamespace(
        id=uuid.UUID(CONV), user_id=uuid.uuid4(), channel="api", title="A question", agent_id=None
    )
    state = SimpleNamespace(
        conversation=conversation,
        user=SimpleNamespace(id=conversation.user_id, email="u@example.com"),
        stored=[],
        queued=[],
        queue_accepts=True,
        writing=asyncio.Event(),
        release=asyncio.Event(),
        turn_cancelled=False,
        stops=[],
    )

    async def _resolve(_db, _slug):
        return SimpleNamespace(id=uuid.uuid4(), name="Agent", config={})

    async def _store(_db, _conv_id, role, content, channel, metadata_json=None):
        assert channel == "api"
        if role == "assistant":
            state.stored.append((content, json.loads(metadata_json) if metadata_json else {}))
        return SimpleNamespace(id=uuid.uuid4(), metadata_json=metadata_json, role=role)

    async def _history(_db, _conv_id):
        return []

    async def _none(*_args, **_kwargs):
        return None

    async def _collect(_db, _ctx, _initial, **_kwargs):
        return ([], [])

    async def _run_agent_chat(_db, _uid, _agent, _history, _message, conversation_id, **kwargs):
        """The agent loop's contract: its ``cancel_event`` is raced by every await."""
        await kwargs["on_token"]("the first half")
        state.writing.set()
        released = asyncio.ensure_future(state.release.wait())
        stopped = asyncio.ensure_future(kwargs["cancel_event"].wait())
        try:
            await asyncio.wait({released, stopped}, return_when=asyncio.FIRST_COMPLETED)
        except asyncio.CancelledError:
            state.turn_cancelled = True
            raise
        finally:
            released.cancel()
            stopped.cancel()
        if kwargs["cancel_event"].is_set():
            return (_CANCELLED_MESSAGE, None)
        await kwargs["on_token"](" and the second")
        return ("the first half and the second", None)

    async def _enqueue(conversation_id, **kwargs):
        state.queued.append((str(conversation_id), kwargs))
        return state.queue_accepts

    async def _stop_work(conversation_id, request_cancel):
        state.stops.append(conversation_id)
        return await request_cancel()

    class _Session:
        async def __aenter__(self):
            return _DB(conversation)

        async def __aexit__(self, *_exc):
            return None

    monkeypatch.setattr(platform_api, "_resolve_platform_agent", _resolve)
    monkeypatch.setattr("app.channels.router.store_message", _store)
    monkeypatch.setattr("app.channels.router.get_conversation_history", _history)
    monkeypatch.setattr("app.services.quota.check_agentic_quota", _none)
    monkeypatch.setattr("app.services.agent_chat.run_agent_chat", _run_agent_chat)
    monkeypatch.setattr("app.services.channel_continuation.platform_chat_refusal", _none)
    monkeypatch.setattr("app.services.cut_turn_resume.enqueue_cut_turn", _enqueue)
    monkeypatch.setattr("app.core.database.async_session", _Session)
    monkeypatch.setattr("app.api.v1.chat.stop_conversation_work", _stop_work)
    monkeypatch.setattr(platform_api, "_collect_generated_attachments", _collect)
    monkeypatch.setattr(chat_turn_guard, "BRIDGE_POLL_SECONDS", 0.02)
    return state


async def _send(chat, client: _Client, *, supports_cancel: bool, client_id: str | None = "panel-1") -> asyncio.Task:
    """Send a message as the ASGI server does; returns once its turn is writing."""
    headers = [(b"x-chat-client-id", client_id.encode())] if client_id else []
    scope = {
        "type": "http",
        "method": "POST",
        "path": "/api/v1/platform/chat/messages",
        "headers": headers,
        "query_string": b"",
    }
    response = await platform_api.send_platform_chat_message(
        platform_api.PlatformChatRequest(
            content="a question", agent_slug="agent", conversation_id=CONV, supports_cancel=supports_cancel
        ),
        request=Request(scope),
        db=_DB(chat.conversation),
        user=chat.user,
    )
    turn = asyncio.create_task(response(scope, client.receive, client.send))
    await asyncio.wait_for(chat.writing.wait(), 5)
    return turn


async def _stop(chat, *, awaiting_send: bool = False, client_id: str = "panel-1", conversation=...) -> dict:
    owned = chat.conversation.id if conversation is ... else conversation
    return await platform_api.cancel_platform_chat_turn(
        platform_api.PlatformChatCancelRequest(conversation_id=CONV, awaiting_send=awaiting_send),
        request=SimpleNamespace(headers={"x-chat-client-id": client_id}),
        db=_DB(owned),
        user=chat.user,
    )


# ── The client goes away ──────────────────────────────────────────────────


async def test_the_turn_of_a_client_that_can_stop_it_outlives_the_client_and_is_replayed(chat):
    client = _Client()
    turn = await _send(chat, client, supports_cancel=True)
    client.gone.set()
    await asyncio.sleep(0.05)
    assert not turn.done()
    assert chat.stored == []

    # The panel comes back: a new client of the conversation's events stream.
    seen: list[dict] = []

    async def _to_panel(frame: dict) -> bool:
        seen.append(frame)
        return True

    panel = asyncio.create_task(relay_turn_frames(CONV, origin="panel-1-back", send=_to_panel))
    try:
        await _wait_until(lambda: any(f.get("type") == "stream" for f in seen))
        chat.release.set()
        await asyncio.wait_for(turn, 5)
        await _wait_until(lambda: any(f.get("type") == "done" for f in seen))
    finally:
        panel.cancel()
        with pytest.raises(asyncio.CancelledError):
            await panel

    assert [content for content, _meta in chat.stored] == ["the first half and the second"]
    text = "".join(f["content"] for f in seen if f["type"] == "stream")
    assert text == "the first half and the second"
    assert seen[-1]["type"] == "done" and seen[-1]["content"] == "the first half and the second"
    assert not await chat_turn_guard.is_turn_active(CONV)


@pytest.mark.parametrize(
    ("supports_cancel", "client_id"),
    [(False, "panel-1"), (False, None), (True, None)],
    ids=["no-stop-route", "anonymous", "stop-route-but-anonymous"],
)
async def test_a_client_that_could_not_stop_or_find_its_turn_again_stops_it_by_leaving(
    chat, supports_cancel, client_id
):
    client = _Client()
    turn = await _send(chat, client, supports_cancel=supports_cancel, client_id=client_id)
    client.gone.set()
    await asyncio.wait_for(turn, 5)

    ((content, _meta),) = chat.stored
    assert content == f"the first half\n\n{platform_api.PLATFORM_STOPPED_NOTE}"
    assert not chat.release.is_set()


async def test_a_turn_without_the_conversation_lock_is_stopped_when_its_client_leaves(chat):
    """Another turn holds the conversation: nothing would carry, or stop, this one."""
    holder = await chat_turn_guard.acquire_turn(CONV)
    client = _Client()
    turn = await _send(chat, client, supports_cancel=True)
    client.gone.set()
    await asyncio.wait_for(turn, 5)
    ((content, _meta),) = chat.stored
    assert content.endswith(platform_api.PLATFORM_STOPPED_NOTE)
    await chat_turn_guard.release_turn_and_drain(CONV, holder)


async def test_a_client_gone_before_the_turn_took_the_lock_is_judged_once_it_did(chat):
    client = _Client()
    client.gone.set()
    turn = await _send(chat, client, supports_cancel=True)
    chat.release.set()
    await asyncio.wait_for(turn, 5)
    assert [content for content, _meta in chat.stored] == ["the first half and the second"]


async def test_a_client_that_stays_gets_the_whole_stream(chat):
    client = _Client()
    turn = await _send(chat, client, supports_cancel=False)
    chat.release.set()
    await asyncio.wait_for(turn, 5)
    start = client.messages[0]
    assert start["status"] == 200
    assert dict(start["headers"])[b"access-control-allow-origin"] == b"*"
    assert client.frames[-1]["type"] == "done"
    assert client.completed


# ── Stop ──────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("client_there", [True, False], ids=["client-there", "client-gone"])
async def test_stop_ends_the_turn_whether_or_not_its_client_is_still_there(chat, client_there):
    client = _Client()
    turn = await _send(chat, client, supports_cancel=True)
    if not client_there:
        client.gone.set()
        await asyncio.sleep(0.05)
        assert not turn.done()
    assert await _stop(chat) == {"status": "cancelled", "turn": "local"}
    await asyncio.wait_for(turn, 5)

    # What was written, as the web chat keeps it: the person knows they stopped it.
    assert [content for content, _meta in chat.stored] == ["the first half"]
    assert chat.stops == [CONV]
    if client_there:
        assert client.frames[-1]["type"] == "cancelled"
        assert client.completed


async def test_stop_reaches_a_turn_running_on_another_replica(chat, monkeypatch):
    client = _Client()
    turn = await _send(chat, client, supports_cancel=True)
    monkeypatch.setattr("app.services.platform_chat_fanout.live_platform_turn", lambda _cid: None)
    assert await _stop(chat) == {"status": "cancelled", "turn": "remote"}
    await asyncio.wait_for(turn, 5)
    assert [content for content, _meta in chat.stored] == ["the first half"]


async def test_stop_with_no_turn_says_so_and_a_kept_one_ends_the_send_on_its_way(chat):
    assert (await _stop(chat))["turn"] == "none"
    assert (await _stop(chat, awaiting_send=True))["turn"] == "none"
    client = _Client()
    turn = await _send(chat, client, supports_cancel=True)
    await asyncio.wait_for(turn, 5)
    assert client.frames[-1]["type"] == "cancelled"


async def test_stop_on_a_conversation_that_is_not_the_callers_is_a_404(chat):
    with pytest.raises(HTTPException) as refused:
        await _stop(chat, conversation=None)
    assert refused.value.status_code == 404
    assert chat.stops == []


async def test_stop_that_cannot_reach_the_turn_is_a_503(chat, monkeypatch):
    async def _down(*_args, **_kwargs):
        raise ConnectionError("redis down")

    monkeypatch.setattr(chat_turn_guard, "request_turn_cancel", _down)
    with pytest.raises(HTTPException) as refused:
        await _stop(chat)
    assert refused.value.status_code == 503


# ── The graceful drain ────────────────────────────────────────────────────


@pytest.mark.parametrize("client_there", [True, False], ids=["client-there", "client-gone"])
async def test_the_drain_queues_a_detached_turn_once_and_stores_no_reply(chat, client_there):
    client = _Client()
    turn = await _send(chat, client, supports_cancel=True)
    if not client_there:
        client.gone.set()
        await asyncio.sleep(0.05)
    turn.cancel(msg=DRAIN)
    await asyncio.wait({turn}, timeout=5)
    assert turn.done()

    assert [conversation_id for conversation_id, _kwargs in chat.queued] == [CONV]
    assert chat.turn_cancelled
    # The next process answers the same message: a reply here would be a second one.
    assert chat.stored == []
    assert not await chat_turn_guard.is_turn_active(CONV)


async def test_the_drain_reaches_a_turn_whose_frame_is_being_written(chat):
    client = _Client()
    turn = await _send(chat, client, supports_cancel=False)
    client.stuck = asyncio.Event()
    chat.release.set()
    await asyncio.wait_for(client.stuck.wait(), 5)
    chat.release.clear()
    turn.cancel(msg=DRAIN)
    await asyncio.wait({turn}, timeout=5)
    assert turn.done()
    assert [conversation_id for conversation_id, _kwargs in chat.queued] == [CONV]


async def test_a_cut_nothing_resumes_stores_what_the_turn_did(chat):
    chat.queue_accepts = False
    client = _Client()
    turn = await _send(chat, client, supports_cancel=True)
    turn.cancel(msg=DRAIN)
    await asyncio.wait({turn}, timeout=5)
    ((content, meta),) = chat.stored
    assert content.startswith("This turn was interrupted before it could finish")
    assert meta["interrupted"] is True


# ── The transport ─────────────────────────────────────────────────────────


async def test_a_client_that_stops_reading_keeps_its_stream_unless_its_turn_can_be_found_again(chat, monkeypatch):
    monkeypatch.setattr(chat_web_transport, "STREAM_WRITE_TIMEOUT_SECONDS", 0.05)
    monkeypatch.setattr(chat_web_transport, "STREAM_ABANDON_SECONDS", 0.05)
    patient = _Client()
    turn = await _send(chat, patient, supports_cancel=False)
    patient.stuck = asyncio.Event()
    chat.release.set()
    await asyncio.wait_for(patient.stuck.wait(), 5)
    await asyncio.sleep(0.2)
    # Still waiting on its client, which could not pick the turn up elsewhere.
    assert not turn.done() and chat.stored == []
    turn.cancel()
    await asyncio.wait({turn}, timeout=5)

    chat.stored.clear()
    chat.writing.clear()
    chat.release.clear()
    detached = _Client()
    turn = await _send(chat, detached, supports_cancel=True)
    detached.stuck = asyncio.Event()
    chat.release.set()
    await asyncio.wait_for(turn, 5)
    assert [content for content, _meta in chat.stored] == ["the first half and the second"]
