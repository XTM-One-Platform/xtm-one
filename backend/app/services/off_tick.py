# SPDX-License-Identifier: Apache-2.0

"""Steps of the scheduler tick that wait on an outside system, run beside it (#7325).

The tick runs every minute and the assignments of the next minute wait for it to
end, so a step that reads a repository, a platform or a model must not run
inside it. :func:`start` runs such a step in a task of the same process:

* one pass of a step at a time on the whole platform (the lock of
  :mod:`app.services.wall_clock_schedule`): a tick that finds the previous pass
  still running starts nothing;
* at most :data:`AT_ONCE` steps at a time in a process, so the steps together
  hold few database connections;
* a pass that fails is logged and the next tick runs it again.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.utils import format_exception_message
from app.services import wall_clock_schedule

logger = logging.getLogger(__name__)

#: The most steps one process runs beside its tick at the same time.
AT_ONCE = 2

#: The passes of this process not ended yet, by step name.
_RUNNING: dict[str, asyncio.Task[None]] = {}
#: The slots of :data:`AT_ONCE` and the event loop they serve.
_slots: tuple[asyncio.AbstractEventLoop, asyncio.Semaphore] | None = None


def _slots_of_this_loop() -> asyncio.Semaphore:
    global _slots
    loop = asyncio.get_running_loop()
    if _slots is None or _slots[0] is not loop:
        _slots = (loop, asyncio.Semaphore(AT_ONCE))
    return _slots[1]


def start(job: wall_clock_schedule.Job, step: Callable[[AsyncSession], Awaitable[object]]) -> bool:
    """Run one pass of *step* in the background, on a session of its own, when *job* is due.

    Answers at once: ``False`` when this process still runs the previous pass.
    """
    previous = _RUNNING.get(job.name)
    if previous is not None and not previous.done():
        return False
    _RUNNING[job.name] = asyncio.get_running_loop().create_task(_run(job, step), name=f"off-tick-{job.name}")
    return True


async def _run(job: wall_clock_schedule.Job, step: Callable[[AsyncSession], Awaitable[object]]) -> None:
    from app.core.database import async_session

    async with _slots_of_this_loop():
        claim = await wall_clock_schedule.claim(job)
        if claim is None:
            return
        try:
            async with async_session() as db:
                done = await step(db)
            if type(done) is int and done > 0:
                logger.info("%s: %d done", job.name, done)
        except Exception as exc:
            logger.error("%s error: %s", job.name, format_exception_message(exc), exc_info=True)
        await wall_clock_schedule.complete(claim)
