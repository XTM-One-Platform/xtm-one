# SPDX-License-Identifier: Apache-2.0

"""The embedded chat's turn, fanned out to the conversation's events streams (#5560).

``POST /api/v1/platform/chat/messages`` streams its turn back on its own
response. A client that also follows the conversation
(``GET /api/v1/platform/chat/conversations/{id}/events``) names itself with
``X-Chat-Client-Id`` on the send: the turn then takes the conversation's turn
lock and publishes every frame through a :class:`chat_turn_stream.TurnPublisher`
whose origin is that id, so

- a second client of the conversation follows the turn live, and a reload
  (or a stream that went half-open in a background tab) resumes it from the
  snapshot;
- the sending client never gets its own turn back on its events stream;
- every frame of the turn names it (``turn_id``), on the send stream from its
  ``turn_started`` on, as the ``@filigran/chatbot`` README asks of a backend
  that names ``events``.

A send without the header, or one that finds the lock held (another turn of
the conversation is running), keeps the former behaviour: its own stream only.
Every step is best-effort: Redis failing costs the fan-out, never the turn.

The turn that holds the lock can be stopped by anyone who may stop the
conversation: ``POST /api/v1/platform/chat/messages/cancel`` on this process
(:func:`live_platform_turn`), or a cancel request read from Redis
(``chat_turn_guard.request_turn_cancel``: the same route on another replica,
the emergency stop). Both set :attr:`PlatformTurnFanout.stop`, which the agent
loop races.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from typing import Any

from app.core.utils import format_exception_message

logger = logging.getLogger(__name__)

#: The header a client of the embedded chat names itself with (the web chat's).
CLIENT_ID_HEADER = "x-chat-client-id"
_CLIENT_ID_MAX_LENGTH = 128


def request_client_id(value: str | None) -> str | None:
    """The client id a request names, or ``None`` when it names none (or an unusable one)."""
    value = (value or "").strip()
    if value and len(value) <= _CLIENT_ID_MAX_LENGTH and value.isprintable():
        return value
    return None


class PlatformTurnFanout:
    """One embedded chat turn's fan-out: the lock, its refresher and the publisher."""

    def __init__(self, conversation_id: str, client_id: str | None) -> None:
        self.conversation_id = conversation_id
        #: The sending client's id; ``None``: the client follows no events stream.
        self.client_id = client_id
        self._token: str | None = None
        self._publisher: Any = None
        self._tasks: list[asyncio.Task[None]] = []
        self._closed = False
        #: Set to end the turn: the agent loop's ``cancel_event``.
        self.stop = asyncio.Event()
        #: ``open`` ran: whether the turn is fanned out is known.
        self.settled = False

    @property
    def active(self) -> bool:
        return self._publisher is not None and not self._closed

    @property
    def turn_id(self) -> str | None:
        return self._publisher.turn_id if self._publisher is not None else None

    async def open(self) -> dict[str, Any] | None:
        """Take the turn and announce it; the ``turn_started`` frame, or ``None`` (no fan-out)."""
        try:
            return await self._open()
        finally:
            self.settled = True

    async def _open(self) -> dict[str, Any] | None:
        if not self.client_id or self._publisher is not None or self._closed:
            return None
        from app.services import chat_turn_guard, chat_turn_stream

        try:
            token = await chat_turn_guard.acquire_turn(self.conversation_id)
        except Exception as exc:
            logger.debug(
                "Embedded chat turn of %s not fanned out: %s", self.conversation_id, format_exception_message(exc)
            )
            return None
        # A Stop this client sent while its send was on its way to the lock.
        with contextlib.suppress(Exception):
            if await chat_turn_guard.consume_pending_cancel(self.conversation_id, self.client_id):
                self.stop.set()
        if not token:
            return None
        self._token = token
        try:
            publisher = chat_turn_stream.TurnPublisher(self.conversation_id, token, origin=self.client_id)
            publisher.start()
        except Exception as exc:
            logger.debug("Embedded chat fan-out unavailable: %s", format_exception_message(exc))
            await self._release()
            return None
        self._publisher = publisher
        _live[self.conversation_id] = self
        self._tasks = [
            asyncio.create_task(self._refresh(), name=f"platform-chat-turn:{self.conversation_id}"),
            asyncio.create_task(self._watch_stop(token), name=f"platform-chat-stop:{self.conversation_id}"),
        ]
        return {"type": "turn_started", "turn_id": publisher.turn_id}

    def publish_user_message(self, message: Any) -> None:
        """Show the send's stored user message on the conversation's other streams.

        Only when the send names a client (it follows the events stream, so
        it never gets its own message back), whether this send becomes the
        turn or finds another one running: the web send does the same. Its
        viewers see the question before the answer streams in, not at the
        end-of-turn refetch.
        """
        if not self.client_id:
            return
        from app.services import chat_turn_stream

        with contextlib.suppress(Exception):
            chat_turn_stream.publish_user_message(self.conversation_id, message, origin=self.client_id)

    def offer(self, frame: dict[str, Any], *, intermediate: bool = False) -> None:
        """Offer one frame of the turn to its viewers, as it is produced.

        Offered where the turn produces it, not where the send stream writes
        it: a send stream that dropped stops writing, and the viewers must
        still follow the turn to its end. *intermediate*: a ``done`` that
        closes one segment of a steered turn, not the turn.
        """
        if not self.active or not isinstance(frame, dict):
            return
        offered = {**frame, "intermediate": True} if intermediate else frame
        with contextlib.suppress(Exception):
            self._publisher.offer(offered)

    def named(self, frame: dict[str, Any] | None) -> dict[str, Any] | None:
        """*frame* as the send stream writes it: a frame of the turn names it (``turn_id``)."""
        if self._publisher is None or not isinstance(frame, dict):
            return frame
        from app.services import chat_turn_stream

        if frame.get("type") in chat_turn_stream.TURN_FRAME_TYPES:
            return {**frame, "turn_id": self._publisher.turn_id}
        return frame

    def queue(self) -> asyncio.Queue[dict[str, Any] | None]:
        """The send stream's frame queue: every frame put on it is offered to the turn's viewers too."""
        return _FanoutQueue(self)

    async def close(self) -> None:
        """End the fan-out: flush the terminal (interrupted when the turn never reached its own), release the lock."""
        if self._closed:
            return
        self._closed = True
        if _live.get(self.conversation_id) is self:
            del _live[self.conversation_id]
        for task in self._tasks:
            task.cancel()
        for task in self._tasks:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        if self._publisher is not None:
            from app.services import chat_turn_stream

            with contextlib.suppress(Exception):
                await self._publisher.aclose(terminal=chat_turn_stream.interrupted_frame())
        await self._release()

    async def _release(self) -> None:
        token, self._token = self._token, None
        if not token:
            return
        from app.services import chat_turn_guard

        try:
            # A web send that folded into this turn: the embedded turn has no
            # inbox bridge, so the fold goes back for the next turn (it is a
            # stored message and shapes it in any case).
            stranded = await chat_turn_guard.release_turn_and_drain(self.conversation_id, token)
            if stranded:
                await chat_turn_guard.requeue_stranded(self.conversation_id, stranded)
        except Exception as exc:
            logger.warning(
                "Could not release the embedded chat turn of %s: %s",
                self.conversation_id,
                format_exception_message(exc),
            )

    async def _refresh(self) -> None:
        from app.services import chat_turn_guard

        while True:
            await asyncio.sleep(chat_turn_guard.REST_REFRESH_INTERVAL_SECONDS)
            token = self._token
            if not token:
                return
            try:
                await chat_turn_guard.refresh_turn(self.conversation_id, token)
            except Exception:
                logger.debug("Embedded chat turn lock refresh failed for %s", self.conversation_id, exc_info=True)

    async def _watch_stop(self, token: str) -> None:
        """Read the cancel request another replica, or the emergency stop, left for this turn."""
        from app.services import chat_turn_guard

        while not self.stop.is_set():
            await asyncio.sleep(chat_turn_guard.BRIDGE_POLL_SECONDS)
            try:
                if await chat_turn_guard.consume_turn_cancel(self.conversation_id, token):
                    self.stop.set()
            except Exception:
                logger.debug("Embedded chat cancel check failed for %s", self.conversation_id, exc_info=True)


#: The fanned-out turns running on this process, by conversation.
_live: dict[str, PlatformTurnFanout] = {}


def live_platform_turn(conversation_id: str) -> PlatformTurnFanout | None:
    """The embedded chat turn holding *conversation_id*'s lock on this process, if any."""
    return _live.get(conversation_id)


class _FanoutQueue(asyncio.Queue[dict[str, Any] | None]):
    """A send stream's queue that offers each frame to the fan-out as the turn produces it."""

    def __init__(self, fanout: PlatformTurnFanout) -> None:
        super().__init__()
        self._fanout = fanout

    async def put(self, item: dict[str, Any] | None) -> None:
        if isinstance(item, dict):
            self._fanout.offer(item)
        await super().put(item)
