# SPDX-License-Identifier: Apache-2.0

"""The threads the CPU-bound steps of CTEM run in, and the time they spend there (#4671)."""

from __future__ import annotations

import asyncio
import contextvars
import time
from collections.abc import Callable
from contextvars import ContextVar
from typing import Literal

#: #4671: the CPU-bound gate steps (:func:`gate.resolve`, :func:`gate.decide`) run in threads at most
#: this many at a time per event loop. Gathered all at once they started about 40 pure-Python threads
#: that competed for the interpreter lock: the loop got it back once in N switches of 5 ms and stalled
#: up to 34 s (ctem.one, 10 Dec 2026). Two keep a pass busy and hand the loop the lock in milliseconds.
CPU_LANE_SIZE = 2


#: #5235: the bulk builds (primary-asset reacher index, held identifiers) take seconds each: they run in a
#: lane of their own, one at a time, so they never hold a place of the gate lane the intake recordings wait on.
BULK_LANE_SIZE = 1


#: #6628: the readers whose OpenCRQ risk scenarios are read at a time, each in its own task (no CPU work).
SCENARIO_LANE_SIZE = 3


_LANE_SIZES: dict[str, int] = {"gate": CPU_LANE_SIZE, "bulk": BULK_LANE_SIZE, "scenarios": SCENARIO_LANE_SIZE}


_CPU_LANES: dict[tuple[asyncio.AbstractEventLoop, str], asyncio.Semaphore] = {}


#: #4409 third reopen: where ``ctem_scope_gate_store.evaluate`` adds its step seconds when its caller passes no
#: *timings* (the decision step of a bulk pass sets it per row, so a test double of ``evaluate`` keeps its signature).
EVALUATE_TIMINGS: ContextVar[dict[str, float] | None] = ContextVar("ctem_gate_evaluate_timings", default=None)


#: #4671: the phases of the pass under way: set by ``ctem_signal_inbox.drain_within``, shared by its workers (the
#: tasks copy the context, the dict is the same), read by its ``drain``; unset outside a pass.
PASS_PHASES: contextvars.ContextVar[dict[str, float] | None] = contextvars.ContextVar(
    "ctem_signal_inbox_pass_phases", default=None
)


#: #4671: the prefix of the CPU seconds a pass spent in the threads of the CPU lane, per work (:func:`add_lane_cpu`).
LANE_CPU_PREFIX = "lane cpu."


#: #4671: the thread CPU clock, bound once: a test replacing this module's ``time`` keeps the lane timing.
_thread_time = time.thread_time


def add_lane_cpu(work: str, seconds: float) -> None:
    """#4671: add the CPU seconds a CPU-lane thread spent on *work* to the pass under way; no-op outside one.

    The record steps are wall time summed over the workers: on a worker whose CPU is saturated every
    step inflates with whatever else runs (``gate resolve`` did not move on ctem.one after #5003 while
    the process spent 13 to 14.5 s of CPU a 16 s pass). The CPU a thread itself spent is exact.
    """
    phases = PASS_PHASES.get()
    if phases is None:
        return
    key = LANE_CPU_PREFIX + work
    phases[key] = phases.get(key, 0.0) + max(0.0, float(seconds))


def cpu_lane(name: str = "gate") -> asyncio.Semaphore:
    """#4671: the CPU lane *name* of the running event loop (one per loop: a semaphore belongs to its loop)."""
    loop = asyncio.get_running_loop()
    lane = _CPU_LANES.get((loop, name))
    if lane is None:
        for gone in [held for held in _CPU_LANES if held[0].is_closed()]:
            del _CPU_LANES[gone]
        lane = _CPU_LANES[(loop, name)] = asyncio.Semaphore(_LANE_SIZES[name])
    return lane


def _timed_cpu[T](work: Callable[[], T]) -> tuple[T, float]:
    """#4671: *work*'s result and the CPU seconds its thread spent on it (run in the lane's thread)."""
    started = _thread_time()
    answer = work()
    return answer, _thread_time() - started


async def run_in_cpu_lane[T](work: Callable[[], T], *, lane: Literal["gate", "bulk"] = "gate") -> T:
    """#4671: *work* (pure, CPU-bound) in a thread once a place of the loop's CPU lane is free.

    The CPU seconds the thread spent go to the signal inbox pass under way, named after the work
    (``resolve``, ``decide``): the pass log then splits the process CPU between the loop and the lane.
    ``lane="bulk"`` (#5235) is for builds of seconds: they queue on their own lane, never on the gate one.
    """

    queued = time.monotonic()
    async with cpu_lane(lane):
        # #5988: the seconds a gate decision waited for a place of the lane, named in its timings: a cut
        # decision of the lookup retry said nothing of the 5-7 s it spent queued behind prefetch resolves.
        timings = EVALUATE_TIMINGS.get()
        if timings is not None:
            timings["lane_wait"] = round(timings.get("lane_wait", 0.0) + time.monotonic() - queued, 3)
        answer, seconds = await asyncio.to_thread(_timed_cpu, work)
    add_lane_cpu(getattr(getattr(work, "func", work), "__name__", "work"), seconds)
    return answer
