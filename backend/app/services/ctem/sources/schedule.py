# SPDX-License-Identifier: Apache-2.0

"""When a source is read: the one schedule of every detached CTEM read (#7208).

A read outlives the background tick, so the tick only starts it. :func:`start` starts a :class:`ScheduledRead` when an
administrator keeps its source on, no run of it is alive in this process and its Redis slot is free. The slot is what
spaces two reads across the workers: without Redis nothing is read. Never on copilot.

A read with its own run (its own lock, its own database sessions) uses the parts: :func:`take_slot`,
:func:`keep_slot`, :func:`is_running` and :func:`launch`.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import uuid
from collections.abc import Awaitable, Callable, Coroutine, Mapping
from dataclasses import dataclass
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

#: ``(session, primary organization, paths on) -> counts``; ``failed`` in the counts is a read not whole.
Run = Callable[[AsyncSession, uuid.UUID, tuple[str, ...]], Awaitable[Mapping[str, int]]]


@dataclass(frozen=True)
class ScheduledRead:
    """One source read on the schedule: what it is, when it is due and what it runs."""

    #: What the logs call it.
    label: str
    provider: str
    #: The trigger paths its ``<provider>:sync`` source feeds; it is read while one of them is on.
    paths: tuple[str, ...]
    #: The Redis key that spaces two reads.
    slot: str
    #: The name of its task.
    task: str
    #: Seconds between two reads.
    cadence: int
    run: Run
    #: Seconds before a failed read is tried again; ``None``: at the next cadence.
    backoff: int | None = None
    #: Seconds the slot is held while the read runs (#5314): the cadence is kept only once it ended, so a killed
    #: worker frees it. ``None``: the slot is taken for the cadence at once.
    lease: int | None = None
    #: Read with every path off when a findings destination asks for the source (#4642).
    on_demand: bool = False
    #: Whether the garbage collector treats the run as a long job (``core.gc_policy``).
    long_job: bool = False


#: The runs alive in this process; a task no one holds could be collected before its end.
RUNNING: set[asyncio.Task[Any]] = set()


def is_running(task: str) -> bool:
    """Whether a run named *task* is alive in this process."""
    return any(t.get_name() == task and not t.done() for t in RUNNING)


def launch(task: str, run: Coroutine[Any, Any, None]) -> None:
    """Start *run* detached, under the name *task*."""
    started = asyncio.create_task(run, name=task)
    RUNNING.add(started)
    started.add_done_callback(RUNNING.discard)


async def take_slot(key: str, seconds: int) -> bool:
    """Take the slot *key* for *seconds*; ``False`` when it is held, or without Redis (no slot, no run)."""
    try:
        from app.core.redis import redis_client

        client = await redis_client()
        return bool(await client.set(key, "1", nx=True, ex=seconds))
    except Exception:  # a whole read is too costly to run at every tick
        return False


async def keep_slot(key: str, seconds: int) -> None:
    """Hold the slot *key* for *seconds* from now, whoever took it."""
    try:
        from app.core.redis import redis_client

        client = await redis_client()
        await client.set(key, "1", ex=seconds)
    except Exception:
        logger.debug("CTEM slot %s not kept: Redis unavailable", key)


async def paths_on(provider: str, paths: tuple[str, ...]) -> tuple[str, ...]:
    """Those of *paths* the ``<provider>:sync`` source is on for; none without a primary organization.

    The exclusion map is the one the recorders trust (30 s cache, else the primary organization's profile).
    """
    from app.core.database import async_session
    from app.services.ctem.signals.signal_sources import (
        cached_exclusions,
        excluded_sources,
        is_excluded,
        remember_exclusions,
    )
    from app.services.ctem.surface.source_kind import SOURCE_KIND
    from app.services.organizations import get_primary

    cached = cached_exclusions()
    if cached is None:
        async with async_session() as db:
            primary = await get_primary(db)
            if primary is None:
                return ()
            excluded = await excluded_sources(db, primary.id)
        remember_exclusions(primary.id, excluded)
    else:
        excluded = cached[1]
    return tuple(p for p in paths if not is_excluded(excluded, p, provider, SOURCE_KIND))


async def _due(read: ScheduledRead) -> tuple[str, ...] | None:
    """The paths *read* is on for, empty when only a destination asks for it; ``None`` when nothing does."""
    paths = await paths_on(read.provider, read.paths)
    if paths:
        return paths
    if read.on_demand:
        from app.services.ctem.surface.source_kind import SOURCE_KIND
        from app.services.exposure_findings import source_in_demand

        if source_in_demand(f"{read.provider}:{SOURCE_KIND}", routed=False):
            return ()
    return None


async def run_now(read: ScheduledRead, paths: tuple[str, ...]) -> None:
    """One run of *read*, then its slot: the backoff after a failure, the cadence once a leased run ended."""
    from app.core.database import async_session
    from app.core.gc_policy import long_job
    from app.services.organizations import get_primary

    failed = True
    try:
        with long_job() if read.long_job else contextlib.nullcontext():
            async with async_session() as db:
                primary = await get_primary(db)
                if primary is None:
                    return
                counts = await read.run(db, primary.id, paths)
        failed = bool(counts.get("failed"))
        logger.info("CTEM %s sync: %s", read.label, counts)
    except Exception:
        logger.warning("CTEM %s sync failed", read.label, exc_info=True)
    if failed and read.backoff is not None:
        await keep_slot(read.slot, read.backoff)
    elif read.lease is not None:
        await keep_slot(read.slot, read.cadence)


async def start(read: ScheduledRead) -> bool:
    """Start *read*, detached, when it is on, not running and its slot is free; whether it started."""
    from app.core.config import settings

    if settings.is_copilot_like or is_running(read.task):
        return False
    paths = await _due(read)
    if paths is None or not await take_slot(read.slot, read.lease or read.cadence):
        return False
    launch(read.task, run_now(read, paths))
    return True
