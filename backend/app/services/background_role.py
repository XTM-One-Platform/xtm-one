# SPDX-License-Identifier: Apache-2.0

"""Where the heavy background work runs: the worker process, the web process as a fallback (#4191).

The CTEM background passes (``ctem_background_passes``) and the scheduled organization syncs
(``organization_context_sync.run_due_syncs``) build profiles, read whole inventories and write
thousands of rows. Run in the web process they share its one event loop with every HTTP request:
on a large inventory a sync blocked that loop 2 to 7 s at a time and every page waited (#4191).

They now run in the SAQ worker process (``app.worker``), which serves no HTTP request:

* the worker starts :func:`run_worker_loops` at startup: it says it holds the background work
  (:data:`HEARTBEAT_KEY`, renewed every :data:`HEARTBEAT_EVERY_SECONDS`, living
  :data:`HEARTBEAT_TTL_SECONDS`), runs the CTEM passes' loop and the scheduled syncs' loop;
* a web process asks :func:`web_runs_background_work` before each CTEM cycle and before the
  scheduler tick's sync step: while a worker holds the work, it skips it;
* a deployment without a live worker (the labs without one, a worker down, Redis unreadable) keeps
  running it in the web process as before, so nothing stops; ``BACKGROUND_WORK_IN_WORKER=false``
  keeps it there on purpose.

The passes keep their own Redis lock and the syncs their per-sync lock, so a web process and a
worker that both run a cycle during a rollout never run one twice at the same time.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

from app.core.config import settings
from app.core.utils import format_exception_message

logger = logging.getLogger(__name__)

#: The key a worker holding the background work renews.
HEARTBEAT_KEY = "xtm:background-work:worker"
#: How often a worker renews it.
HEARTBEAT_EVERY_SECONDS = 10.0
#: How long it lives: a worker silent this long has left the work to the web processes.
#: #4671: minutes, not 30 s. A worker whose loop a CPU-bound pass holds for 30 s is busy, not gone:
#: with 30 s the web pods took the passes over and the same pass stopped their loop (ctem.one,
#: 10 Dec 2026: 24 stall dumps and 23 readiness 503 on one web pod in 3.5 minutes). A worker that
#: stops clears the key at once (:func:`stop_holding_it`); only a worker that dies silently waits this long.
HEARTBEAT_TTL_SECONDS = 180
#: Seconds between two runs of the due organization syncs in the worker (the scheduler tick's cadence).
SYNC_LOOP_SECONDS = 60.0


def in_worker_enabled() -> bool:
    """Whether the worker takes the background work (``BACKGROUND_WORK_IN_WORKER``, on by default)."""
    return bool(getattr(settings, "background_work_in_worker", True))


async def say_worker_holds_it() -> None:
    """Renew :data:`HEARTBEAT_KEY` once. Never raises: an unreadable Redis leaves the web processes in charge."""
    try:
        from app.core.redis import redis_client

        client: Any = await redis_client()
        await client.set(HEARTBEAT_KEY, f"{time.time():.0f}", ex=HEARTBEAT_TTL_SECONDS)
    except Exception as exc:
        logger.debug("Background work heartbeat not written: %s", format_exception_message(exc))


async def stop_holding_it() -> None:
    """At the worker's stop: hand the work back at once rather than after the TTL. Never raises."""
    try:
        from app.core.redis import redis_client

        client: Any = await redis_client()
        await client.delete(HEARTBEAT_KEY)
    except Exception as exc:
        logger.debug("Background work heartbeat not cleared: %s", format_exception_message(exc))


async def worker_holds_it() -> bool:
    """Whether a live worker holds the background work now; False when Redis cannot be read."""
    try:
        from app.core.redis import redis_client

        client: Any = await redis_client()
        return bool(await client.exists(HEARTBEAT_KEY))
    except Exception as exc:
        logger.debug("Background work heartbeat not read: %s", format_exception_message(exc))
        return False


async def web_runs_background_work() -> bool:
    """Whether a web process runs the CTEM passes and the scheduled syncs now: not while a worker holds them."""
    if not in_worker_enabled():
        return True
    return not await worker_holds_it()


async def _heartbeat_loop() -> None:
    while True:
        await say_worker_holds_it()
        await asyncio.sleep(HEARTBEAT_EVERY_SECONDS)


async def run_due_syncs_once() -> int:
    """The due organization syncs, in a session of their own; how many ran. Never raises."""
    from app.core.database import async_session
    from app.core.gc_policy import long_job
    from app.services.inventory.sync import run_due_syncs

    try:
        with long_job():
            async with async_session() as db:
                return await run_due_syncs(db)
    except Exception as exc:
        logger.error("Organization sync scheduler error: %s", format_exception_message(exc), exc_info=True)
        return 0


async def _sync_loop() -> None:
    while True:
        synced = await run_due_syncs_once()
        if synced:
            logger.info("Organization context: %d scheduled sync(s) ran in the worker", synced)
        await asyncio.sleep(SYNC_LOOP_SECONDS)


async def _upgrade_repairs_once() -> None:
    """#4671: the CTEM one-off repairs of an upgrade, once at the worker's start, one after the other."""
    try:
        from app.services.ctem.repairs.upgrade_repairs import run_in_worker

        await run_in_worker()
    except Exception as exc:  # never stops the heartbeat or the loops beside it
        logger.error("CTEM upgrade repairs not run in the worker: %s", format_exception_message(exc))


#: #6288 slice 2: the part of the background work that holds the heartbeat: the CTEM passes' cycle, the due
#: syncs and, once, the upgrade repairs.
PASSES = "passes"
#: #6288 slice 2: the signal inbox's own drain loop (#4671 slice 4b), which can run in a process of its own and
#: side by side with another (its claim is ``SKIP LOCKED``).
INBOX = "inbox"
#: #6288 slice 2: one more drain loop of the signal inbox beside the :data:`INBOX` process, which alone keeps the
#: ``signal_inbox`` pass-run record (one record per pass name, so a second tracked drain would overwrite it).
INBOX_SIDE = "inbox-side"
#: Every part: what one process runs when the work is not split.
ALL_PARTS: frozenset[str] = frozenset({PASSES, INBOX})


async def run_worker_loops(parts: frozenset[str] = ALL_PARTS) -> None:
    """The worker's background work, or the *parts* of it this process runs (#6288 slice 2).

    :data:`PASSES`: the heartbeat, the CTEM passes' loop, the due syncs' loop and, once, the CTEM upgrade
    repairs (#4671). :data:`INBOX`: the signal inbox's own drain loop (#4671 slice 4b). A process that runs
    :data:`PASSES` without :data:`INBOX` leaves the inbox to the processes that drain it: the cycle's
    ``signal inbox`` pass stands aside there too. :data:`INBOX_SIDE`: the same drain loop, untracked, beside
    the :data:`INBOX` process that keeps the pass-run record.

    The heartbeat is written before any loop starts, so a web process stops taking the work at its next
    cycle. Cancelled at the worker's stop, which clears the heartbeat (only the process that holds it).
    """
    from app.services.ctem.scheduling import background_passes as ctem_background_passes

    holds_heartbeat = PASSES in parts
    tasks: list[asyncio.Task[Any]] = []
    if holds_heartbeat:
        if INBOX not in parts:
            ctem_background_passes.leave_signal_inbox_to_its_own_process()
        await say_worker_holds_it()
        logger.info("Background work (CTEM passes, scheduled organization syncs) runs in this process")
        tasks += [
            asyncio.create_task(_heartbeat_loop(), name="background-work-heartbeat"),
            asyncio.create_task(ctem_background_passes.run_loop(role="worker"), name="ctem-background-passes"),
            asyncio.create_task(_sync_loop(), name="organization-sync-schedule"),
            asyncio.create_task(_upgrade_repairs_once(), name="ctem-upgrade-repairs"),
        ]
    if INBOX_SIDE in parts and INBOX not in parts:
        ctem_background_passes.drain_signal_inbox_untracked()
    if INBOX in parts or INBOX_SIDE in parts:
        tasks.append(
            asyncio.create_task(ctem_background_passes.run_signal_inbox_loop(), name="ctem-signal-inbox-drain")
        )
    try:
        await asyncio.gather(*tasks)
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if holds_heartbeat:
            await stop_holding_it()
