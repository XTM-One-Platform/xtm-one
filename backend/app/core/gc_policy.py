# SPDX-License-Identifier: Apache-2.0

"""Garbage collection pauses bounded by what is new, never by the size of the heap (#4152).

Why
---
CPython's cyclic collector walks every tracked object of the generations it
collects with the GIL held: nothing else runs in the process meanwhile, the
event loop included, whichever thread the collection started on. A full
collection walks the whole heap, about 130 ns an object. On a production-sized
organization the web workers hold 20 to 30 million objects (the matcher stack,
the case views, the asset and software stores) and every full collection stopped
the loop for 2.5 to 4.2 s, dozens of them back to back while a large read built
its rows: every stall dump of the event loop was taken inside a collection, on
top of whatever frame had allocated last. Moving that frame to a thread does not
help: the collection *is* the pause.

What
----
``gc.freeze()`` moves every object alive now to a permanent generation that
collections skip. It costs two list pointers and takes nothing away from
reference counting: a frozen object is still freed the moment nothing refers to
it.

1. **Startup.** Once the process has started, its heap (modules, classes, the
   schema, the registries) is collected once and frozen: it lives as long as
   the process does.
2. **A slow collection freezes what it walked.** A collection that took
   ``GC_FREEZE_AFTER_SECONDS`` of CPU or more has just shown that what it kept
   is alive and costly to walk again: it is frozen on the spot. A process
   with no interval thaw (the SAQ worker) freezes after a full collection
   only (#6299): a young one leaves the objects of the work in flight
   unwalked, and frozen they outlive it until memory pressure. The next
   collections walk what was allocated since, so a pause is bounded by that
   threshold plus what the process allocates between two full collections,
   whatever the heap holds.
3. **A larger young generation** (``GC_YOUNG_THRESHOLD``). A full collection is
   considered every hundred young ones. With Python's 2,000 that is every
   200,000 objects kept: a read building millions of rows ran dozens of full
   collections, each walking everything built so far. With 10,000 it is every
   million objects, about 0.13 s to walk, frozen at once: a structure is walked
   once, in pauses of that size, and request-scoped objects die young.
4. **Thaw.** The one thing a frozen heap keeps is a reference *cycle* that
   became garbage after it was frozen. So the heap is thawed
   (``gc.unfreeze()``), collected whole and frozen again every
   ``GC_THAW_INTERVAL_SECONDS``, and sooner when the container's memory reaches
   :data:`MEMORY_PRESSURE_RATIO` of its limit, only when something was frozen
   since the last time. A thaw that reclaims little waits twice as long before
   the next one (up to :data:`MAX_THAW_BACKOFF` times). That whole-heap
   collection is the one long pause left; it is logged with what it reclaimed,
   so its cost and its use are both measured. The SAQ worker thaws under
   memory pressure (``GC_WORKER_THAW_INTERVAL_SECONDS``, 0 by default: its
   interval thaws stopped its loop 5 to 15 s each, #6163) and, #6299, once its
   frozen heap has grown by :data:`FROZEN_GROWTH_RATIO` (at least
   :data:`FROZEN_GROWTH_MIN_OBJECTS`) over its smallest size after a whole-heap
   collection: a job of several minutes is alive when a full collection freezes
   it, and its cycles outlived it until memory pressure, when the resident set no
   longer came down. A heap that does not grow is never thawed. A job of
   :data:`LONG_JOB_SECONDS` or more run under :func:`long_job` asks for that
   collection when it ends: a growth thaw in the middle of it took its working set
   for the live heap, and what it left dead then stayed under the raised limit.
   :data:`JOB_MEMORY_AFTER_SECONDS` after the last job, a process that still holds
   :data:`JOB_KEPT_BYTES` more than before it is collected and counted once more.
5. **Heap census** (#6299). A memory or growth thaw, at most every
   :data:`HEAP_CENSUS_SPACING_SECONDS`, and every collection that follows a long job,
   counts the live heap by type between its
   collection and the freeze that follows (the one instant ``gc.get_objects()``
   sees the whole heap, alive), with the process's own resident set: the worker
   container runs three interpreters, and a working set near the limit is then
   named by what holds it, in the logs, without a debugger on the pod.
6. **Memory sample** (#6299). Every :data:`MEMORY_SAMPLE_INTERVAL_SECONDS` from
   install, whatever the pressure, the process logs its resident set beside the
   interpreter's allocated blocks and the frozen object count: no pause, no walk.
   A short-lived pod still gives a trend: blocks that grow with the resident set
   are live objects (a retainer); a resident set that grows over flat blocks is
   the allocator.
7. **Freed memory goes back to the system** (#6299). What a burst freed stays in
   the C library's heaps, resident, until ``malloc_trim``: on the worker the
   resident set climbed to the container's limit over a live heap that did not
   grow. It is given back after every memory or growth thaw, and every
   :data:`MEMORY_RELEASE_INTERVAL_SECONDS` in a process with no interval thaw
   (the worker), off the event loop, and logged with the resident set before and
   after.

A process whose collections are fast is left alone but for its startup heap: it
never freezes again and never thaws. The policy is process wide (the collector
is), installed once by the web worker and by the SAQ worker from inside their
event loop, and never under the test runner, whose session freezes its own heap.
"""

from __future__ import annotations

import asyncio
import gc
import logging
import os
import sys
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager, nullcontext
from typing import Any

from app.core.process_memory import release_freed_memory

logger = logging.getLogger("app.gc_policy")

#: How often the policy looks at what the collector did: its report, a thaw that is due.
TICK_SECONDS = 5.0
#: The freezes are reported at most this often, counted since the last line.
REPORT_INTERVAL_SECONDS = 300.0
#: A thaw that finds fewer unreachable objects than this per second it paused the
#: process was not worth its pause: the next one waits twice as long.
THAW_WORTH_OBJECTS_PER_SECOND = 100_000
#: How many times its interval a thaw that reclaims little may wait.
MAX_THAW_BACKOFF = 8
#: The share of the container's memory limit at which a thaw no longer waits for its interval.
MEMORY_PRESSURE_RATIO = 0.85
#: Under memory pressure, the least time between two thaws (times the backoff).
MEMORY_THAW_SPACING_SECONDS = 120.0
#: #6299: a process with no interval thaw collects its whole heap once the frozen heap holds this share more
#: objects than the smallest a whole-heap collection left, and at least the count below more. On ctem.one the
#: worker's frozen heap went from 2.2 to 8.6 million objects over organization syncs of 4 to 10 minutes each,
#: 6.4 million of them dead cycles, while its container stayed under the memory pressure that thaws it.
FROZEN_GROWTH_RATIO = 0.5
FROZEN_GROWTH_MIN_OBJECTS = 1_000_000
#: #6299: a job run under :func:`long_job` for this long or more has its garbage collected when it ends. On ctem.one
#: a growth thaw in the middle of the organization syncs raised the limit from 2.5 to 4.7 million frozen objects:
#: the 1.9 million dead ones found later stayed under it for more than an hour.
LONG_JOB_SECONDS = 60.0
#: #6299: why a whole-heap collection runs when a long job ended.
JOB_END = "job end"
#: #6299: this long after the last long job ended, the process looks at its memory once: the caches the job filled
#: have expired by then (ten minutes, the longest of the CTEM gate). When it kept :data:`JOB_KEPT_BYTES` or more over
#: what it held before the job, its heap is collected and counted: on ctem.one (27 Dec 2026) the process of the syncs
#: kept 850 MiB for an hour, under the frozen limit, and no line said whether it was alive, dead or free.
JOB_MEMORY_AFTER_SECONDS = 900.0
JOB_KEPT_BYTES = 512 * 1024 * 1024
#: #6299: why a whole-heap collection runs for the memory a long job left.
JOB_MEMORY = "job memory"
#: #6299: the collections that follow a long job, and every one after which freed memory goes back to the system.
JOB_REASONS = (JOB_END, JOB_MEMORY)
RECLAIM_REASONS = ("memory", "growth", *JOB_REASONS)
#: #6299: the frozen objects are counted at most this often (the collector walks their list to count them).
FROZEN_COUNT_EVERY_SECONDS = 60.0
#: #4671: the container's memory files are read at most this often. Each read is an ``open`` on
#: the loop thread, one more point where it gives the interpreter lock back to a busy thread.
MEMORY_READ_EVERY_SECONDS = 30.0

#: Per cgroup version: the limit file, the statistics file and the line of it that
#: counts anonymous memory (the heap, never the page cache the kernel reclaims itself).
_CGROUP_MEMORY = (
    ("/sys/fs/cgroup/memory.max", "/sys/fs/cgroup/memory.stat", "anon"),
    ("/sys/fs/cgroup/memory/memory.limit_in_bytes", "/sys/fs/cgroup/memory/memory.stat", "total_rss"),
)
#: #6299: the generation a full collection reports to ``gc.callbacks``.
FULL_GENERATION = 2
#: #6299: a memory or growth thaw counts the live heap by type at most this often (the count walks it once more).
#: A collection that follows a long job counts whatever the time since the last one: on ctem.one (27 Dec 2026) a
#: growth thaw ten minutes before the end of the syncs kept it silent, and what they left had no name.
HEAP_CENSUS_SPACING_SECONDS = 900.0
#: #6299: every this often from install, whatever the pressure, a memory sample line (resident, blocks, frozen).
MEMORY_SAMPLE_INTERVAL_SECONDS = 600.0
#: #6299: a process with no interval thaw gives the memory it freed back to the system this often.
MEMORY_RELEASE_INTERVAL_SECONDS = 600.0
#: #6299: the types the census names, largest first.
HEAP_CENSUS_TOP = 20
_PROC_STATM = "/proc/self/statm"
#: cgroup v1 writes "no limit" as a page-rounded 2^63: anything past this is none.
_NO_LIMIT = 1 << 60


def container_memory() -> tuple[int, int] | None:
    """The container's anonymous memory and its limit, in bytes; ``None`` without a limit."""
    for limit_path, stat_path, key in _CGROUP_MEMORY:
        try:
            with open(limit_path, encoding="ascii") as handle:
                limit = int(handle.read().strip())
            if not 0 < limit < _NO_LIMIT:
                return None
            with open(stat_path, encoding="ascii") as handle:
                for line in handle:
                    name, _, value = line.partition(" ")
                    if name == key:
                        return int(value), limit
        except (OSError, ValueError):
            # No such cgroup version here, or "max": no limit to compare with.
            continue
    return None


def process_resident_bytes() -> int | None:
    """#6299: this process's resident set, in bytes (``/proc/self/statm``); ``None`` where it cannot be read.

    The worker container runs three interpreters (#6221, #6288): the container's figure does not say which one
    holds the memory, this one does.
    """
    try:
        with open(_PROC_STATM, encoding="ascii") as handle:
            pages = int(handle.read().split()[1])
    except (OSError, ValueError, IndexError):
        return None
    try:
        return pages * os.sysconf("SC_PAGE_SIZE")
    except (OSError, ValueError, AttributeError):
        return None


def heap_census(objects: list[Any], top: int = HEAP_CENSUS_TOP) -> list[tuple[str, int]]:
    """#6299: the *top* types of *objects* by count, as ``module.QualName``, largest first."""
    counts: dict[type, int] = {}
    for obj in objects:
        kind = type(obj)
        counts[kind] = counts.get(kind, 0) + 1
    ranked = sorted(counts.items(), key=lambda item: item[1], reverse=True)[: max(0, top)]
    return [(f"{kind.__module__}.{kind.__qualname__}", count) for kind, count in ranked]


class GcPolicy:
    """Freeze what a slow collection walked; collect the whole heap now and then, and freeze it again."""

    def __init__(
        self,
        name: str,
        *,
        young_threshold: int = 10_000,
        freeze_after_seconds: float = 0.1,
        thaw_interval_seconds: float = 1800.0,
        collector: Any = gc,
        clock: Callable[[], float] = time.monotonic,
        cpu_clock: Callable[[], float] | None = None,
        memory: Callable[[], tuple[int, int] | None] = container_memory,
        release: Callable[[], bool] = release_freed_memory,
    ) -> None:
        self.name = name
        self.young_threshold = max(0, int(young_threshold))
        self.freeze_after = max(0.001, float(freeze_after_seconds))
        self.thaw_interval = max(0.0, float(thaw_interval_seconds))
        self._gc = collector
        self._clock = clock
        # The CPU time of the collecting thread: the collection's own work, never the
        # time another thread held the GIL while one of its callbacks ran.
        thread_cpu: Callable[[], float] = getattr(time, "thread_time", time.perf_counter)
        self._cpu_clock: Callable[[], float] = cpu_clock if cpu_clock is not None else thread_cpu
        self._memory = memory
        #: Slow collections that froze the heap, and the seconds they took since the last thaw.
        self.freezes = 0
        self.frozen_seconds = 0.0
        #: Whole-heap collections run, what the last one cost, and how long the next one waits.
        self.thaws = 0
        self.whole_heap_seconds = 0.0
        self.thaw_backoff = 1
        #: #6119: slow collections that froze nothing because memory was under pressure.
        self.pressure_skips = 0
        self._installed = False
        self._thawing = False
        #: The thread running a thaw, and whether its whole-heap collection started.
        self._thaw_thread: int | None = None
        self._thaw_ran = False
        self._started: float | None = None
        self._previous_threshold: tuple[int, ...] | None = None
        self._freezes_at_thaw = 0
        self._pressure_skips_at_thaw = 0
        self._last_thaw_at = clock()
        self._freezes_at_report = 0
        self._last_report_at = clock()
        self._longest = 0.0
        self._loop: asyncio.AbstractEventLoop | None = None
        self._timer: asyncio.TimerHandle | None = None
        #: #4671: the last memory reading and when it was taken (see :data:`MEMORY_READ_EVERY_SECONDS`).
        self._memory_read_at: float | None = None
        self._memory_seen: tuple[int, int] | None = None
        #: #6299: when the last heap census ran (``None``: never), and what it found.
        self._census_at: float | None = None
        self.last_census: dict[str, Any] | None = None
        self._resident: Callable[[], int | None] = process_resident_bytes
        #: #6299: when the policy was installed and when the last memory sample ran, and what it read.
        self._installed_at: float | None = None
        self._sampled_at: float | None = None
        self.last_sample: dict[str, Any] | None = None
        #: #6299: gives freed memory back to the system; when it last ran, and whether it is running now.
        self._release = release
        self._released_at: float = clock()
        self._releasing = False
        #: #6299: the smallest frozen heap a whole-heap collection left, and when the frozen objects were last counted.
        self._frozen_floor = 0
        self._frozen_counted_at: float | None = None
        #: #6299: the frozen heap measured with no long job running, the long jobs running, whether one just ended.
        self._settled_floor = 0
        self._long_jobs = 0
        self._job_ended = False
        #: #6299: the resident set before the last long jobs, and when to compare it with what they left (``None``: never).
        self._resident_before_jobs: int | None = None
        self._job_memory_at: float | None = None

    # ── lifecycle ────────────────────────────────────────────────────────

    def install(self, loop: asyncio.AbstractEventLoop | None = None) -> None:
        """Take the collector over: the young threshold, the collection hook, the periodic look.

        With a *loop* the policy looks at the collector every :data:`TICK_SECONDS`
        on it, so a thaw runs on the loop thread, where the finalizers of what it
        collects (connections, transports, tasks) belong. Without one the caller
        calls :meth:`maintain` itself.
        """
        if self._installed:
            return
        self._installed = True
        if self.young_threshold:
            previous = tuple(self._gc.get_threshold())
            self._previous_threshold = previous
            self._gc.set_threshold(self.young_threshold, *previous[1:])
        if self.on_collection not in self._gc.callbacks:
            self._gc.callbacks.append(self.on_collection)
        now = self._clock()
        self._last_thaw_at = now
        self._last_report_at = now
        self._installed_at = now
        self._sampled_at = now
        self._released_at = now
        self._loop = loop
        if loop is not None:
            self._timer = loop.call_later(TICK_SECONDS, self._tick)
        logger.info(
            "Garbage collection policy '%s' installed: young generation of %s objects, a collection of "
            "%.2fs or more freezes what it walked, whole heap collected %s",
            self.name,
            self.young_threshold or "Python's default number of",
            self.freeze_after,
            f"every {self.thaw_interval:.0f}s at most"
            if self.thaw_interval
            else "under memory pressure or once the frozen heap has grown",
        )

    def stop(self) -> None:
        """Give the collector back (teardown). The heap stays frozen: the process is leaving."""
        timer, self._timer = self._timer, None
        if timer is not None:
            timer.cancel()
        self._loop = None
        if not self._installed:
            return
        self._installed = False
        while self.on_collection in self._gc.callbacks:
            self._gc.callbacks.remove(self.on_collection)
        previous, self._previous_threshold = self._previous_threshold, None
        if previous is not None:
            self._gc.set_threshold(*previous)

    def freeze_startup_heap(self) -> None:
        """Collect what startup left behind, then freeze what it built: no collection walks it again.

        The one whole-heap collection of a process that never thaws, paid before it
        serves. The collection after the freeze walks the unfrozen heap, empty by
        then: it only tells the collector that its old generation starts from nothing.
        """
        if not self._installed:
            return
        self._thawing = True
        try:
            started = self._cpu_clock()
            found = int(self._gc.collect() or 0)
            seconds = self._cpu_clock() - started
            self._gc.freeze()
            self._gc.collect()
        finally:
            self._thawing = False
        self.whole_heap_seconds = seconds
        self._last_thaw_at = self._clock()
        self._frozen_floor = self._settled_floor = self._frozen_objects() or 0
        logger.info(
            "Garbage collection policy '%s': startup heap collected in %.1fs (%d unreachable object(s) "
            "found) and frozen",
            self.name,
            seconds,
            found,
        )

    # ── the collection hook (any thread, one collection at a time) ───────

    def on_collection(self, phase: str, info: dict[str, Any]) -> None:
        """``gc.callbacks`` hook: freeze the heap when the collection that just ended was slow.

        It runs inside the collector, on whichever thread triggered the
        collection: no lock, no log, a few numbers.
        """
        if phase == "start":
            self._started = self._cpu_clock()
            if self._thawing and threading.get_ident() == self._thaw_thread:
                self._thaw_ran = True
            return
        started, self._started = self._started, None
        if started is None or self._thawing:
            return
        if not self.thaw_interval and info.get("generation", FULL_GENERATION) < FULL_GENERATION:
            # #6299: without an interval thaw (the worker) only a full collection freezes: it just walked the whole
            # unfrozen heap, so what it leaves is alive. A young one froze the pass in flight with it, which died
            # frozen; on ctem.one the first memory thaw found 3,052,698 such objects after 74 freezes.
            return
        seconds = self._cpu_clock() - started
        if seconds < self.freeze_after:
            return
        if self._under_pressure():
            # #6119: near the container's limit nothing is frozen any more: the garbage a burst leaves after a
            # freeze is only reclaimed by a whole-heap thaw, and a heap frozen at 8 GB was the OOM kill.
            self.pressure_skips += 1
            return
        # What this collection kept is alive and was costly to walk: never again.
        self._gc.freeze()
        self.freezes += 1
        self.frozen_seconds += seconds
        if seconds > self._longest:
            self._longest = seconds

    # ── the periodic look (the event loop thread) ────────────────────────

    def _tick(self) -> None:
        self._timer = None
        try:
            self.maintain()
        except Exception:
            logger.debug("Garbage collection policy maintenance failed", exc_info=True)
        if self._loop is not None and self._installed:
            self._timer = self._loop.call_later(TICK_SECONDS, self._tick)

    def maintain(self) -> None:
        """Report the freezes since the last report, and thaw when one is due."""
        now = self._clock()
        fresh = self.freezes - self._freezes_at_report
        if fresh > 0 and now - self._last_report_at >= REPORT_INTERVAL_SECONDS:
            logger.info(
                "Garbage collection policy '%s': %d slow collection(s) froze the heap in the last %.0fs "
                "(longest %.2fs); %.1fs of collections frozen since the last whole-heap collection",
                self.name,
                fresh,
                now - self._last_report_at,
                self._longest,
                self.frozen_seconds,
            )
            self._freezes_at_report = self.freezes
            self._last_report_at = now
            self._longest = 0.0
        # #6119: the reading the collection hook decides on (freeze or not) stays fresh, at most one read every
        # MEMORY_READ_EVERY_SECONDS, whether or not a thaw is due.
        self._memory_reading(now)
        self._sample(now)
        reason = self.thaw_reason(now)
        if reason:
            self.thaw(reason)
        if reason in RECLAIM_REASONS:
            self._give_back(now, f"after a {reason} collection")
        elif not self.thaw_interval and now - self._released_at >= MEMORY_RELEASE_INTERVAL_SECONDS:
            self._give_back(now, "periodic")

    def _give_back(self, now: float, reason: str) -> None:
        """#6299: give the memory this process freed back to the system, one call at a time, off the event loop."""
        if self._releasing:
            return
        self._releasing = True
        self._released_at = now
        if self._loop is not None:
            self._loop.run_in_executor(None, self._release_now, reason)
        else:
            self._release_now(reason)

    def _release_now(self, reason: str) -> None:
        try:
            before = self._resident()
            started = time.perf_counter()
            released = self._release()
            seconds = time.perf_counter() - started
            after = self._resident()
        except Exception:
            logger.debug("Garbage collection policy memory release failed", exc_info=True)
            return
        finally:
            self._releasing = False
        if released and before is not None and after is not None:
            logger.info(
                "Garbage collection policy '%s': freed memory given back to the system in %.2fs (%s): "
                "process resident %.0f MiB before, %.0f MiB after",
                self.name,
                seconds,
                reason,
                before / 1048576,
                after / 1048576,
            )

    def _sample(self, now: float) -> None:
        """#6299: log the process's memory every :data:`MEMORY_SAMPLE_INTERVAL_SECONDS`, under pressure or not.

        Three cheap reads, no collection and no walk of the heap: the process's resident set, the blocks the
        interpreter's allocator holds (``sys.getallocatedblocks``) and the objects frozen out of the collector.
        Read side by side over a pod's life, they tell live growth (blocks follow the resident set) from
        allocator growth (the resident set climbs over flat blocks), even on a pod replaced within the hour.
        """
        if self._sampled_at is not None and now - self._sampled_at < MEMORY_SAMPLE_INTERVAL_SECONDS:
            return
        self._sampled_at = now
        frozen = self._frozen_objects()
        memory = self._memory_seen
        uptime = now - (self._installed_at if self._installed_at is not None else now)
        resident = self._resident()
        blocks = sys.getallocatedblocks()
        self.last_sample = {
            "uptime": uptime,
            "resident": resident,
            "blocks": blocks,
            "frozen": frozen,
            "container": memory,
        }
        logger.info(
            "Garbage collection policy '%s': memory sample %.0f min after install: process resident %s, "
            "%d interpreter block(s) allocated, %s object(s) frozen, container %s",
            self.name,
            uptime / 60,
            f"{resident / 1048576:.0f} MiB" if resident is not None else "unknown",
            blocks,
            frozen if frozen is not None else "unknown",
            f"{memory[0] / 1048576:.0f} of {memory[1] / 1048576:.0f} MiB" if memory is not None else "unknown",
        )

    def thaw_reason(self, now: float | None = None) -> str | None:
        """Why a whole-heap collection is due now: ``interval`` or one of :data:`RECLAIM_REASONS`, or ``None``."""
        if not self._installed:
            return None
        if self._job_end_due(self._clock() if now is None else now):
            return JOB_END
        if self._job_memory_due(self._clock() if now is None else now):
            return JOB_MEMORY
        if self.freezes == self._freezes_at_thaw and self.pressure_skips == self._pressure_skips_at_thaw:
            # Nothing was frozen since the last whole-heap collection, and no slow collection was left unfrozen
            # under memory pressure (#6119: the heap a memory thaw froze again can hold cycles that died since; a
            # skipped freeze is a reason to collect it whole, or the pressure that skipped it never clears).
            return None
        now = self._clock() if now is None else now
        since = now - self._last_thaw_at
        if self.thaw_interval and since >= self.thaw_interval * self.thaw_backoff:
            return "interval"
        # #6119: memory pressure is never backed off: a thaw that found little does not make the next OOM wait.
        if since >= MEMORY_THAW_SPACING_SECONDS:
            memory = self._memory_reading(now)
            if memory is not None and memory[0] >= MEMORY_PRESSURE_RATIO * memory[1]:
                return "memory"
        # #6299: growth is backed off, so a job still running is not walked again every two minutes.
        if not self.thaw_interval and since >= MEMORY_THAW_SPACING_SECONDS * self.thaw_backoff and self._grown(now):
            return "growth"
        return None

    def _frozen_objects(self) -> int | None:
        """#6299: the objects frozen out of the collector; ``None`` where the collector does not count them."""
        count = getattr(self._gc, "get_freeze_count", None)
        return int(count()) if callable(count) else None

    @contextmanager
    def long_job(self) -> Iterator[None]:
        """#6299: run a job whose working set may be frozen while it runs, and look at the heap when it ends."""
        started = self._clock()
        if not self.thaw_interval and not self._long_jobs and self._job_memory_at is None:
            self._resident_before_jobs = self._resident()
        self._long_jobs += 1
        try:
            yield
        finally:
            self._long_jobs -= 1
            if not self.thaw_interval and self._clock() - started >= LONG_JOB_SECONDS:
                self._job_ended = True
                self._job_memory_at = self._clock() + JOB_MEMORY_AFTER_SECONDS

    def _job_end_due(self, now: float) -> bool:
        """#6299: whether a long job that ended left the frozen heap past the limit of the heap measured without one.

        Asked once per job, whatever was frozen since the last whole-heap collection: that one may have frozen the
        job itself. A heap still under its limit answers no and is not walked.
        """
        if not self._job_ended or now - self._last_thaw_at < MEMORY_THAW_SPACING_SECONDS:
            return False
        self._job_ended = False
        frozen = self._frozen_objects()
        return frozen is not None and frozen >= self._limit_over(self._settled_floor)

    def _job_memory_due(self, now: float) -> bool:
        """#6299: whether the process still holds :data:`JOB_KEPT_BYTES` more than before the long jobs that ended.

        Asked once per run of jobs, with none running. What it holds then is where the next jobs are measured from,
        so memory that is alive for good is walked once, never after each job.
        """
        if self._job_memory_at is None or now < self._job_memory_at or self._long_jobs:
            return False
        if now - self._last_thaw_at < MEMORY_THAW_SPACING_SECONDS:
            return False
        self._job_memory_at = None
        before, held = self._resident_before_jobs, self._resident()
        if before is None or held is None:
            return False
        logger.info(
            "Garbage collection policy '%s': process resident %.0f MiB before its long jobs, %.0f MiB %.0f min after",
            self.name,
            before / 1048576,
            held / 1048576,
            JOB_MEMORY_AFTER_SECONDS / 60,
        )
        return held - before >= JOB_KEPT_BYTES

    @staticmethod
    def _limit_over(floor: int) -> float:
        return floor + max(FROZEN_GROWTH_MIN_OBJECTS, FROZEN_GROWTH_RATIO * floor)

    def _frozen_limit(self) -> float:
        """#6299: the frozen objects past which a process with no interval thaw collects its whole heap."""
        return self._limit_over(self._frozen_floor)

    def _grown(self, now: float) -> bool:
        """#6299: whether the frozen heap is past its limit, counted at most every :data:`FROZEN_COUNT_EVERY_SECONDS`."""
        if self._frozen_counted_at is not None and now - self._frozen_counted_at < FROZEN_COUNT_EVERY_SECONDS:
            return False
        self._frozen_counted_at = now
        frozen = self._frozen_objects()
        return frozen is not None and frozen >= self._frozen_limit()

    def _keep_floor(self, backoff: int, reason: str) -> None:
        """#6299: the frozen heap a whole-heap collection just left, as the floor its growth is measured from.

        A smaller heap lowers the floor. One still past its limit does not raise it at once: it may be a job still
        running, whose cycles die with it. The next collection waits twice as long, and at the longest wait the
        heap is taken as the live one. Whatever a collection found, only a heap back under its limit ends the wait.
        After a long job, with no other running, what is left is the live heap: it is the floor, higher or lower.
        """
        frozen = self._frozen_objects()
        if frozen is None:
            return
        if reason in JOB_REASONS and not self._long_jobs:
            self._frozen_floor = self._settled_floor = frozen
            self.thaw_backoff = 1
            return
        self._settled_floor = min(self._settled_floor, frozen)
        if not self._frozen_floor or frozen < self._frozen_floor:
            self._frozen_floor = frozen
        if frozen < self._frozen_limit():
            self.thaw_backoff = 1
        elif backoff * 2 >= MAX_THAW_BACKOFF:
            self._frozen_floor = frozen
            self.thaw_backoff = 1
        else:
            self.thaw_backoff = backoff * 2

    def _under_pressure(self) -> bool:
        """#6119: whether the last memory reading was at :data:`MEMORY_PRESSURE_RATIO` of the limit or more (no read)."""
        seen = self._memory_seen
        return seen is not None and seen[0] >= MEMORY_PRESSURE_RATIO * seen[1]

    def _memory_reading(self, now: float) -> tuple[int, int] | None:
        """#4671: the container's memory, read at most every :data:`MEMORY_READ_EVERY_SECONDS`."""
        if self._memory_read_at is None or now - self._memory_read_at >= MEMORY_READ_EVERY_SECONDS:
            self._memory_seen = self._memory()
            self._memory_read_at = now
        return self._memory_seen

    def thaw(self, reason: str = "interval") -> int:
        """Collect the whole heap, frozen objects included, and freeze it again.

        The one long pause the policy keeps: it reclaims the reference cycles that
        became garbage after they were frozen. Returns the unreachable objects found.
        """
        automatic = self._gc.isenabled()
        self._thaw_thread = threading.get_ident()
        self._thaw_ran = False
        self._thawing = True
        # No automatic collection between the steps: another thread's allocation would walk
        # the thawed heap a second time.
        self._gc.disable()
        try:
            started = self._cpu_clock()
            self._gc.unfreeze()
            found = int(self._gc.collect() or 0)
            seconds = self._cpu_clock() - started
            census = self._census(reason) if self._thaw_ran else None
            self._gc.freeze()
            # The collector weighs what is promoted against the size of its old generation at
            # the last full collection: the whole heap, a moment ago. Collecting the unfrozen
            # heap, empty by now, resets that size to what is new.
            self._gc.collect()
        finally:
            self._thawing = False
            self._thaw_thread = None
            if automatic:
                self._gc.enable()
        if not self._thaw_ran:
            # Another thread was collecting, so nothing ran: the heap is frozen again as it
            # was and the next look tries again.
            return 0
        freezes = self.freezes - self._freezes_at_thaw
        self.thaws += 1
        self.whole_heap_seconds = seconds
        self.frozen_seconds = 0.0
        self._freezes_at_thaw = self.freezes
        self._pressure_skips_at_thaw = self.pressure_skips
        self._last_thaw_at = self._clock()
        # A fresh reading for the next memory check: this collection changed what the heap holds.
        self._memory_read_at = None
        worth_it = found >= THAW_WORTH_OBJECTS_PER_SECOND * seconds
        backoff = self.thaw_backoff
        self.thaw_backoff = 1 if worth_it else min(self.thaw_backoff * 2, MAX_THAW_BACKOFF)
        if not self.thaw_interval:
            self._keep_floor(backoff, reason)
        # #4671: the spacing is two numbers: the interval, and the shorter one memory pressure allows.
        if self.thaw_interval:
            spacing = (
                f"the next one runs after {self.thaw_interval * self.thaw_backoff:.0f}s, or after "
                f"{MEMORY_THAW_SPACING_SECONDS:.0f}s under memory pressure"
            )
        else:
            spacing = (
                f"the next one runs under memory pressure or past {self._frozen_limit():.0f} frozen objects, "
                f"{MEMORY_THAW_SPACING_SECONDS:.0f}s after this one at the earliest"
            )
        logger.info(
            "Garbage collection policy '%s': whole heap collected in %.1fs (%s), %d unreachable "
            "object(s) found after %d freeze(s); %s",
            self.name,
            seconds,
            reason,
            found,
            freezes,
            spacing,
        )
        if census is not None:
            self._report_census(census)
        return found

    # ── the heap census (#6299) ──────────────────────────────────────────

    def _census(self, reason: str) -> dict[str, Any] | None:
        """Count the live heap by type, right after a memory or growth thaw collected it whole and before it is frozen again.

        That instant is the one where ``gc.get_objects()`` sees every tracked object of the process (a frozen
        object is invisible to it) and where what it sees is alive (the collection just ran). It runs under
        memory pressure or after a growth (#6299), at most every :data:`HEAP_CENSUS_SPACING_SECONDS`: a working
        set that climbs is then measured by what holds it, by type, by process, in the logs. A collection
        that follows a long job always counts: the ones before it saw the job's own objects, it sees what is left.
        """
        get_objects = getattr(self._gc, "get_objects", None)
        if reason not in RECLAIM_REASONS or get_objects is None:
            return None
        now = self._clock()
        spaced = self._census_at is None or now - self._census_at >= HEAP_CENSUS_SPACING_SECONDS
        if reason not in JOB_REASONS and not spaced:
            return None
        self._census_at = now
        started = self._cpu_clock()
        objects = get_objects()
        try:
            tracked = len(objects)
            top = heap_census(objects)
        finally:
            del objects
        return {
            "reason": reason,
            "tracked": tracked,
            "top": top,
            "blocks": sys.getallocatedblocks(),
            "resident": self._resident(),
            "seconds": self._cpu_clock() - started,
        }

    def _report_census(self, census: dict[str, Any]) -> None:
        self.last_census = census
        resident = census["resident"]
        logger.info(
            "Garbage collection policy '%s': heap census after a %s collection (%.1fs): process resident %s, "
            "%d object(s) tracked, %d interpreter block(s) allocated; largest types: %s",
            self.name,
            census["reason"],
            census["seconds"],
            f"{resident / 1048576:.0f} MiB" if resident is not None else "unknown",
            census["tracked"],
            census["blocks"],
            ", ".join(f"{name} {count}" for name, count in census["top"]),
        )


_policy: GcPolicy | None = None


def _under_test_runner() -> bool:
    """Whether pytest runs this process: its session froze its own heap, which is not ours to thaw."""
    return "pytest" in sys.modules


def install_gc_policy(name: str) -> GcPolicy | None:
    """Install the process's policy from settings, on the running loop. Idempotent.

    ``None`` when ``GC_POLICY_ENABLED`` is off or under the test runner. The
    ``worker`` process reads ``GC_WORKER_THAW_INTERVAL_SECONDS`` (0 by default:
    the whole heap under memory pressure or once the frozen heap has grown, #6163, #6299), every other process
    ``GC_THAW_INTERVAL_SECONDS``. Called
    from inside the event loop the process serves on. Never raises: a process
    without the policy collects as Python does.
    """
    global _policy
    from app.core.config import settings

    if not settings.gc_policy_enabled or _under_test_runner():
        return None
    try:
        if _policy is None:
            _policy = GcPolicy(
                name,
                young_threshold=settings.gc_young_threshold,
                freeze_after_seconds=settings.gc_freeze_after_seconds,
                thaw_interval_seconds=(
                    settings.gc_worker_thaw_interval_seconds if name == "worker" else settings.gc_thaw_interval_seconds
                ),
            )
        try:
            loop: asyncio.AbstractEventLoop | None = asyncio.get_running_loop()
        except RuntimeError:
            loop = None
        _policy.install(loop)
    except Exception:
        logger.warning("Garbage collection policy '%s' could not be installed", name, exc_info=True)
        return None
    return _policy


def freeze_startup_heap() -> None:
    """Collect and freeze the heap the process built while starting, when the policy is installed. Never raises."""
    if _policy is not None:
        try:
            _policy.freeze_startup_heap()
        except Exception:
            logger.debug("Garbage collection policy startup freeze failed", exc_info=True)


def long_job() -> AbstractContextManager[None]:
    """#6299: the context a background job of several minutes runs in: its garbage is collected when it ends."""
    return _policy.long_job() if _policy is not None else nullcontext()


def stop_gc_policy() -> None:
    """Give the collector back at teardown. Never raises."""
    global _policy
    policy, _policy = _policy, None
    if policy is not None:
        try:
            policy.stop()
        except Exception:
            logger.debug("Garbage collection policy stop failed", exc_info=True)
