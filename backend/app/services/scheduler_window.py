# SPDX-License-Identifier: Apache-2.0

"""When the scheduler ticks: once per minute for the whole platform (#7089).

Every web worker runs ``main._autonomous_loop``. Time is cut into one-minute
windows on the clock of Redis, the only clock the pods share, and each window
has its own key: the first worker to set it runs that window's tick, the others
skip it. The loops sleep until the next window opens, so the length of a tick
never moves the following one. Sleeping a fixed 60 s after each tick did, and an
every-minute schedule lost a window each time those seconds added up to a minute.

A window opens :data:`WINDOW_OPENS_AT_SECOND` seconds past the minute. The sweeps
read due schedules on the clock of their own pod: a pod a few seconds late
would, right at the minute, still read the previous one and leave the new cron
slot unserved.
"""

from __future__ import annotations

import asyncio
import logging
import random
import time
from typing import Any

from app.core.utils import format_exception_message

logger = logging.getLogger(__name__)

WINDOW_SECONDS = 60.0

#: The second of the minute a window opens at: how late the clock of a pod may be.
WINDOW_OPENS_AT_SECOND = 5.0

#: How long past the opening a loop wakes, so the drift of its own clock since it
#: last read the time of Redis never wakes it in the window before.
WAKE_MARGIN_SECONDS = 0.25

#: How far into a window the work every worker does may fall (:func:`own_moment`).
OWN_MOMENT_RANGE_SECONDS = (5.0, 40.0)

#: A window's key outlives the window: no worker can run the same one again.
WINDOW_KEY_TTL_SECONDS = 180

#: The one key of the builds before #7089, set for 55 s from any moment. It is
#: honoured during a rolling deployment (:func:`_older_build_ticked`).
#: Temporary: remove it, and what reads it, after 2027-02-28.
OLDER_BUILD_KEY = "copilot:scheduler_tick_lock"
_OLDER_BUILD_VALUE = "1"
_OLDER_BUILD_TTL_SECONDS = 55
_OLDER_BUILD_MARGIN_SECONDS = 15


def _wall_clock() -> float:
    return time.time()


def own_moment() -> float:
    """The second of a window at which this worker does the work every worker does.

    Drawn once per process: the workers all wake when a window opens, and would
    otherwise reach the database together.
    """
    return random.uniform(*OWN_MOMENT_RANGE_SECONDS)  # noqa: S311 - spreading load, not a secret


class SchedulerClock:
    """The time of Redis, carried between two reads by the event loop's own clock.

    Until the first read, and while Redis does not answer, the pod's clock stands in.
    """

    def __init__(self) -> None:
        self._offset = _wall_clock() - self._elapsed()

    @staticmethod
    def _elapsed() -> float:
        return asyncio.get_running_loop().time()

    async def sync(self, redis: Any) -> None:
        seconds, microseconds = await redis.time()
        self._offset = int(seconds) + int(microseconds) / 1_000_000 - self._elapsed()

    def _since_first_opening(self) -> float:
        return self._offset + self._elapsed() - WINDOW_OPENS_AT_SECOND

    def window(self) -> int:
        """The window open now."""
        return int(self._since_first_opening() // WINDOW_SECONDS)

    def into(self, window: int) -> float:
        """The seconds elapsed since *window* opened, negative before it does."""
        return self._since_first_opening() - window * WINDOW_SECONDS

    async def sleep_until(self, window: int, second: float = 0.0) -> None:
        """Sleep until *second* of *window*; returns at once when it has passed."""
        await asyncio.sleep(max(0.0, second + WAKE_MARGIN_SECONDS - self.into(window)))


async def claim_window(redis: Any, clock: SchedulerClock, window: int) -> bool:
    """Whether this worker runs the tick of *window*: one worker of the platform gets ``True``.

    The key is never released: a tick that failed is not run again by another worker.
    """
    if not await redis.set(f"copilot:scheduler_tick:{window}", "1", nx=True, ex=WINDOW_KEY_TTL_SECONDS):
        return False
    try:
        return not await _older_build_ticked(redis, clock, window)
    except Exception as exc:
        # The window is this worker's: giving it up here would lose it for everyone.
        logger.warning("Scheduler key of older builds not read: %s", format_exception_message(exc))
        return True


async def _older_build_ticked(redis: Any, clock: SchedulerClock, window: int) -> bool:
    """Whether a worker of an older build already ran a tick inside *window*.

    Either way the older builds' key is then held until after the next window
    opens, so their workers run no tick while a worker of this build does.
    """
    ttl = int(WINDOW_SECONDS - clock.into(window)) + _OLDER_BUILD_MARGIN_SECONDS
    if await redis.set(OLDER_BUILD_KEY, str(window), nx=True, ex=ttl):
        return False
    holder, left_ms = await redis.get(OLDER_BUILD_KEY), await redis.pttl(OLDER_BUILD_KEY)
    await redis.set(OLDER_BUILD_KEY, str(window), ex=ttl)
    if holder != _OLDER_BUILD_VALUE:
        return False
    return bool(_OLDER_BUILD_TTL_SECONDS - left_ms / 1000 <= clock.into(window))
