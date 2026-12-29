# SPDX-License-Identifier: Apache-2.0

"""The pause of the intake while a purge or a resync runs."""

from __future__ import annotations

import asyncio
import os
import socket
import uuid
from contextvars import ContextVar
from typing import Any

from app.services.ctem.core import redis_connection

#: The Redis key of the intake pause; its TTL ends a pause a lost pod never lifted.
PAUSE_KEY = "ctem:signals:intake-paused"


#: The Redis key that keeps a second job out, and the one that holds the job status.
JOB_LOCK_KEY = "ctem:signals:purge-job"


#: The liveness key of the job's process (#3129): set with the job lock to this process's
#: :data:`_OWNER` token and refreshed every :data:`ALIVE_REFRESH_SECONDS`; a job lock or a pause
#: whose owner's liveness key is gone belongs to a dead process, read as interrupted at once.
ALIVE_KEY = "ctem:signals:purge-alive"


ALIVE_TTL_SECONDS = 90


#: The value of the job lock, the pause and the liveness key this process writes. A lock or a pause
#: valued ``1`` was written by an older build: no liveness key, so it is live only while the job's
#: status keeps being written (#3140, :data:`LEGACY_STALE_SECONDS`).
OWNER = f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex[:8]}"


_LEGACY = "1"


STATUS_KEY = "ctem:signals:purge-status"


STATUS_TTL_SECONDS = 7 * 24 * 3600


#: A legacy lock or pause whose job status has not been written for longer than this is dead (#3140):
#: a live job of an older build writes its progress every few seconds while it reads, so its status
#: left still for one liveness TTL is read like a lost liveness key.
LEGACY_STALE_SECONDS = ALIVE_TTL_SECONDS


#: The pause and the job of this process, read first (a Redis outage never lets intake through mid-purge here).
LOCAL: dict[str, Any] = {"paused": False, "status": None}


JOBS: set[asyncio.Task[Any]] = set()


#: Set by the job for its own resync step: ``record_signal`` records through the pause there only.
RESYNC_BYPASS: ContextVar[bool] = ContextVar("ctem_signal_purge_resync", default=False)


async def intake_paused() -> bool:
    """True while a purge job holds signal intake paused (this process, or any pod through Redis).

    Fails open on a Redis error: an unreachable store never stops intake for good.
    """
    if LOCAL["paused"]:
        return True
    try:
        client = await redis_connection.connect()
        return await held_by_live_process(client, await client.get(PAUSE_KEY))
    except Exception:
        return False


async def held_by_live_process(client: Any, owner: Any) -> bool:
    """True when a job lock or pause valued *owner* belongs to a live process (#3129).

    Absent: False. ``1`` (an older build): True while the job status was written within
    :data:`LEGACY_STALE_SECONDS` (#3140). A token: True while its liveness key still holds that
    token, or while this process runs the job.
    """
    if not owner:
        return False
    if owner == _LEGACY:
        return await _legacy_live(client)
    if owner == OWNER and any(not task.done() for task in JOBS):
        return True
    return bool(await client.get(ALIVE_KEY) == owner)


async def status_age_seconds(client: Any) -> float | None:
    """Seconds since the job status was last written, read off its TTL (every write resets it to
    :data:`STATUS_TTL_SECONDS`, an older build's included); None when unknown."""
    ttl = await client.ttl(STATUS_KEY)
    if ttl is None or int(ttl) < 0:
        return None
    return float(max(STATUS_TTL_SECONDS - int(ttl), 0))


async def _legacy_live(client: Any) -> bool:
    """Whether a lock or pause valued ``1`` belongs to a live job of an older build (#3140).

    Live while its status keeps moving; dead once it was not written for :data:`LEGACY_STALE_SECONDS`
    (the job's process stopped in a rollout). An unknown age keeps the TTL rule.
    """
    try:
        age = await status_age_seconds(client)
    except Exception:
        return True
    return age is None or age <= LEGACY_STALE_SECONDS


async def job_running() -> bool:
    """True while a purge job runs on any pod: a job of this process, the intake pause or the job lock.

    The scheduled CTEM passes skip their tick on it for the whole job (#2820: intake itself reopens
    after the delete step). A Redis error answers False for the lock: a lost store never stops them for good.
    """
    if any(not task.done() for task in JOBS):
        return True
    if await intake_paused():
        return True
    try:
        client = await redis_connection.connect()
        return await held_by_live_process(client, await client.get(JOB_LOCK_KEY))
    except Exception:
        return False
