# Copyright (c) 2025-2026 Filigran SAS
#
# This file is part of the XTM One Enterprise Edition ("EE") and is
# licensed under the XTM One Enterprise Edition License (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://github.com/XTM-One-Platform/xtm-one/blob/main/LICENSE
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.

"""Platform chat turns that run detached from the request that started them.

A ``stream: false`` call to ``POST /api/v1/platform/chat/messages`` holds one
HTTP connection for the whole turn. Anything between the caller and the
platform may drop a connection older than its own limit: an ingress
controller reloading its configuration keeps its old workers, and their open
connections, only for its worker shutdown timeout (240 s by default). The turn
then runs on and stores its answer, and the caller never receives it (#4705).

With ``wait: false`` the route answers 202 at once with a turn id, runs the
turn as a task of the process, and records its answer here. The caller polls
``GET /api/v1/platform/chat/turns/{turn_id}``: each poll is a short request,
so no reload can cut the answer.

The record lives in Redis under ``chat:detached:{turn_id}`` for
:data:`RECORD_TTL_SECONDS`. While the turn runs, its process refreshes
``alive_until`` every :data:`HEARTBEAT_SECONDS`; a running record whose
``alive_until`` has passed belongs to a process that stopped before it
answered (a deployment, a node drain), which the poll answers as a retryable
platform restart.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import time
from collections.abc import Coroutine
from dataclasses import dataclass
from typing import Any

from app.core.utils import format_exception_message

logger = logging.getLogger(__name__)

#: How long a turn's record, its answer included, can be read after its start.
RECORD_TTL_SECONDS = 3600
#: How often a running turn's process says it is still alive.
HEARTBEAT_SECONDS = 20
#: How long a running record counts as alive after the last heartbeat.
ALIVE_GRACE_SECONDS = 90

RUNNING = "running"
DONE = "done"

# Strong references to the running turns: the event loop keeps only weak ones.
_tasks: set[asyncio.Task[None]] = set()


def _key(turn_id: str) -> str:
    return f"chat:detached:{turn_id}"


@dataclass(frozen=True, slots=True)
class DetachedTurn:
    """A detached turn as its poll reads it."""

    turn_id: str
    user_id: str
    conversation_id: str
    state: str
    started_at: float
    alive_until: float
    status_code: int | None = None
    content: Any = None
    headers: dict[str, str] | None = None

    @property
    def lost(self) -> bool:
        """Running, but its process stopped saying so: it will never answer."""
        return self.state == RUNNING and self.alive_until < time.time()


async def _write(record: dict[str, Any]) -> None:
    from app.core.redis import redis_client

    redis = await redis_client()
    await redis.set(_key(record["turn_id"]), json.dumps(record), ex=RECORD_TTL_SECONDS)


async def _read_raw(turn_id: str) -> dict[str, Any] | None:
    from app.core.redis import redis_client

    redis = await redis_client()
    raw = await redis.get(_key(turn_id))
    if raw is None:
        return None
    value = json.loads(raw)
    return value if isinstance(value, dict) else None


async def start(turn_id: str, *, user_id: str, conversation_id: str, run: Coroutine[Any, Any, None]) -> None:
    """Record the turn as running and start *run*, the coroutine that answers it.

    Raises when the record cannot be written: the caller then answers the turn
    on the request instead, and *run* is closed unstarted.
    """
    now = time.time()
    try:
        await _write(
            {
                "turn_id": turn_id,
                "user_id": user_id,
                "conversation_id": conversation_id,
                "state": RUNNING,
                "started_at": now,
                "alive_until": now + ALIVE_GRACE_SECONDS,
            }
        )
    except Exception:
        run.close()
        raise
    task = asyncio.create_task(run, name=f"platform-chat-detached-{turn_id}")
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)


async def keep_alive(turn_id: str) -> None:
    """Refresh the running record's ``alive_until`` until cancelled."""
    while True:
        await asyncio.sleep(HEARTBEAT_SECONDS)
        try:
            record = await _read_raw(turn_id)
            if record is None or record.get("state") != RUNNING:
                return
            record["alive_until"] = time.time() + ALIVE_GRACE_SECONDS
            await _write(record)
        except Exception as exc:
            logger.warning(
                "Detached platform chat turn %s: heartbeat failed: %s", turn_id, format_exception_message(exc)
            )


async def finish(turn_id: str, *, status_code: int, content: Any, headers: dict[str, str] | None = None) -> None:
    """Record the turn's answer, the one the synchronous call would have returned."""
    try:
        record = await _read_raw(turn_id) or {"turn_id": turn_id}
        record.update(
            {
                "state": DONE,
                "status_code": status_code,
                "content": content,
                "headers": headers or None,
                "alive_until": time.time(),
            }
        )
        await _write(record)
    except Exception as exc:
        # The answer is stored in the conversation either way; the poll then
        # reads the record as lost and the caller retries.
        logger.warning(
            "Detached platform chat turn %s: answer %d not recorded: %s",
            turn_id,
            status_code,
            format_exception_message(exc),
        )


async def read(turn_id: str) -> DetachedTurn | None:
    """The turn's record, or ``None`` when there is none (unknown, or past its TTL)."""
    with contextlib.suppress(ValueError):
        record = await _read_raw(turn_id)
        if record is None:
            return None
        return DetachedTurn(
            turn_id=str(record.get("turn_id") or turn_id),
            user_id=str(record.get("user_id") or ""),
            conversation_id=str(record.get("conversation_id") or ""),
            state=str(record.get("state") or RUNNING),
            started_at=float(record.get("started_at") or 0.0),
            alive_until=float(record.get("alive_until") or 0.0),
            status_code=record.get("status_code"),
            content=record.get("content"),
            headers=record.get("headers"),
        )
    return None
