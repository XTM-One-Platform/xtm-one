# SPDX-License-Identifier: Apache-2.0

"""Event-loop stall watchdog: turns silent hangs into actionable logs.

Why this exists
-----------------------------
Production pods repeatedly stopped answering ``GET /api/health`` for
80-120 s with a completely silent log stream, were killed by the kubelet,
and recovered — 15 confirmed occurrences with zero diagnostic output,
because a blocked event loop cannot log anything *while* it is blocked.

This watchdog produces evidence from inside the hang:

1. A **heartbeat task** on the monitored loop updates a monotonic timestamp
   every ``interval`` seconds. After every wake-up it also measures how late
   it ran; when the lag exceeds the stall threshold it logs a WARNING with
   the observed lag and a bounded summary of ``asyncio.all_tasks()`` stacks
   (the post-stall report).
2. A **sampler daemon thread** — immune to the loop being blocked — checks
   the heartbeat's freshness. When the heartbeat goes stale past the
   threshold it dumps the *current stack of the event-loop thread* via
   ``sys._current_frames()``, i.e. the exact frame that is blocking the
   loop, WHILE the stall is still in progress. Long stalls are re-dumped
   every ``redump_interval`` seconds.
3. On POSIX, ``faulthandler.register(SIGUSR1)`` is installed once so an
   operator can ``kill -USR1 <pid>`` a wedged process and get all thread
   stacks on stderr even if logging itself is stuck.
4. A **garbage collection timer** (``gc.callbacks``, installed once) says in
   each stack dump whether a collection is running and since when, and logs
   every collection of at least :data:`SLOW_COLLECTION_SECONDS` with its
   generation (#4152): on ctem.one the 2.5 to 3.2 s web stalls were dumped
   inside collection callbacks (weakref removals, ``_collection_gced``) on
   top of whatever frame allocated last, which named the wrong culprit.

5. A **busy episode** line (#7318): when the process keeps about one core busy for
   :data:`BUSY_EPISODE_SECONDS`, one line at its end names the work by the CPU each
   thread was measured to use, and the loop's tasks by the CPU of the loop thread. A
   stack dump names what the loop runs when it is sampled: with another thread holding
   the interpreter lock, that is a victim.

The watchdog is intentionally cheap: one timestamp write per interval on
the loop, one comparison and one process CPU read per interval on the sampler
thread, which reads the CPU of each thread only while the process is busy.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import faulthandler
import functools
import gc
import logging
import signal
import sys
import threading
import time
import traceback
from pathlib import Path
from types import FrameType
from typing import Any

logger = logging.getLogger("app.loop_watchdog")

#: A garbage collection at least this long is logged with its generation (#4152).
SLOW_COLLECTION_SECONDS = 0.5
#: The collection in progress, if any: its start (monotonic) and generation.
#: One collection runs at a time per interpreter, under the GIL.
_collection: dict[str, Any] = {"started": None, "generation": None}
#: The last collection that ended: when (monotonic), how long, its generation and thread.
#: The sampler thread cannot run while a collection holds the GIL, so the stall dump of
#: a loop a collection blocked is written just after it ended.
_last_collection: dict[str, Any] = {"ended": None, "seconds": 0.0, "generation": None, "thread": None}
#: A collection that ended this recently, and took this long, is named in a stall dump.
_RECENT_COLLECTION_SECONDS = 2.0
_NOTABLE_COLLECTION_SECONDS = 0.2
#: The clock of the collection timer (a test sets its own).
_clock = time.monotonic

# Bound the post-stall asyncio task report so a pathological task count can
# never turn the diagnostic itself into a log bomb.
_MAX_TASKS_IN_REPORT = 25
_MAX_FRAMES_PER_TASK = 3


@functools.cache
def _register_sigusr1_dump() -> bool:
    """Register a SIGUSR1 all-thread stack dump (POSIX only).

    ``functools.cache`` on a zero-argument function makes this a one-shot
    latch: the body runs exactly once per process, every later call is a
    cached no-op. Returns whether the handler was installed (Windows has no
    ``SIGUSR1``, and restricted environments may refuse the registration —
    diagnostics only, never fail startup over it).
    """
    if not hasattr(signal, "SIGUSR1"):
        return False
    try:
        faulthandler.register(signal.SIGUSR1, all_threads=True, chain=True)
        logger.debug("SIGUSR1 stack-dump handler registered")
        return True
    except (ValueError, RuntimeError, OSError):
        logger.debug("Could not register SIGUSR1 stack dump", exc_info=True)
        return False


def _time_collection(phase: str, info: dict[str, Any]) -> None:
    """``gc.callbacks`` hook: keep the running collection, log a slow one (#4152)."""
    if phase == "start":
        _collection["started"] = _clock()
        _collection["generation"] = info.get("generation")
        return
    started = _collection["started"]
    _collection["started"] = None
    if started is None:
        return
    ended = _clock()
    seconds = ended - started
    if seconds >= _NOTABLE_COLLECTION_SECONDS:
        _last_collection.update(
            ended=ended,
            seconds=seconds,
            generation=info.get("generation"),
            thread=threading.current_thread().name,
        )
    if seconds >= SLOW_COLLECTION_SECONDS:
        logger.warning(
            "Garbage collection of generation %s took %.1fs on thread '%s' (%s collected, %s uncollectable)",
            info.get("generation"),
            seconds,
            threading.current_thread().name,
            info.get("collected"),
            info.get("uncollectable"),
        )


@functools.cache
def _register_collection_timer() -> bool:
    """Install :func:`_time_collection` once per process (same latch as the SIGUSR1 dump)."""
    if _time_collection not in gc.callbacks:
        gc.callbacks.append(_time_collection)
    return True


def _collection_note() -> str:
    """Whether a garbage collection is running now or just ended, for a stack dump (#4152)."""
    started = _collection["started"]
    if started is None:
        ended = _last_collection["ended"]
        if ended is not None and _clock() - ended <= _RECENT_COLLECTION_SECONDS:
            return (
                f"A garbage collection of generation {_last_collection['generation']} ended "
                f"{_clock() - ended:.1f}s ago after {_last_collection['seconds']:.1f}s "
                f"on thread '{_last_collection['thread']}'."
            )
        return "No garbage collection running."
    return (
        f"A garbage collection of generation {_collection['generation']} "
        f"has been running for {_clock() - started:.1f}s."
    )


def _format_loop_thread_stack(thread_id: int) -> str:
    """Best-effort snapshot of the event-loop thread's current stack."""
    frame = sys._current_frames().get(thread_id)
    if frame is None:
        return "<event-loop thread stack unavailable>"
    return "".join(traceback.format_stack(frame))


def _summarize_tasks(loop: asyncio.AbstractEventLoop) -> str:
    """Bounded one-line-per-task summary of the loop's pending tasks."""
    try:
        tasks = [t for t in asyncio.all_tasks(loop) if not t.done()]
    except RuntimeError:
        return "<task enumeration unavailable>"
    lines: list[str] = [f"{len(tasks)} pending task(s)"]
    for task in tasks[:_MAX_TASKS_IN_REPORT]:
        frames = task.get_stack(limit=_MAX_FRAMES_PER_TASK)
        if frames:
            top = frames[-1]
            where = f"{top.f_code.co_filename}:{top.f_lineno} in {top.f_code.co_name}"
        else:
            where = "<no stack>"
        lines.append(f"  - {task.get_name()} @ {where}")
    if len(tasks) > _MAX_TASKS_IN_REPORT:
        lines.append(f"  ... and {len(tasks) - _MAX_TASKS_IN_REPORT} more")
    return "\n".join(lines)


#: #7318: the share of one core from which the process counts as busy: one interpreter fills one core at most.
BUSY_CORE_SHARE = 0.7
#: How long the process must stay busy for its episode to be logged.
BUSY_EPISODE_SECONDS = 30.0
#: An episode ends once the process has not been busy for this long.
BUSY_EPISODE_GAP_SECONDS = 10.0
#: The works one episode line names, the most CPU first, and the application calls that name one.
_WORKS_IN_REPORT = 5
_CALLS_IN_WORK = 4
_APP_DIR = str(Path(__file__).resolve().parents[1])


def _thread_cpu_seconds() -> dict[int, float]:
    """The CPU seconds of each live thread by its identifier; empty where the system does not say (not Linux)."""
    out: dict[int, float] = {}
    for thread in threading.enumerate():
        if thread.ident is None or thread.native_id is None:
            continue
        try:
            # Nanoseconds on a CPU: the first field. Read by path, so a thread that just ended is a missing file.
            text = Path(f"/proc/self/task/{thread.native_id}/schedstat").read_text()
            out[thread.ident] = int(text.split()[0]) / 1e9
        except (OSError, ValueError, IndexError):
            continue
    return out


def _work_of(frame: FrameType | None) -> str:
    """The first application calls of a thread's stack, outermost first: what it was asked to do."""
    calls: list[str] = []
    while frame is not None:
        if frame.f_code.co_filename.startswith(_APP_DIR):
            calls.append(frame.f_code.co_name)
        frame = frame.f_back
    return " > ".join(calls[::-1][:_CALLS_IN_WORK]) or "outside the application"


def _task_name(loop: asyncio.AbstractEventLoop) -> str:
    """The task *loop* runs now: its name, or its coroutine when it was given none."""
    try:
        task = asyncio.current_task(loop)
    except RuntimeError:
        task = None
    if task is None:
        return "event loop"
    name = task.get_name()
    if name.startswith("Task-"):
        name = getattr(task.get_coro(), "__qualname__", name)
    return f"task {name}"


@dataclasses.dataclass
class _BusyEpisode:
    """#7318: a stretch during which the process kept about one core busy, and the CPU of each work in it."""

    started: float
    last_busy: float
    process_cpu: float = 0.0
    works: dict[str, float] = dataclasses.field(default_factory=dict)

    def line(self) -> str:
        works = sorted(self.works.items(), key=lambda work: -work[1])[:_WORKS_IN_REPORT]
        return "; ".join(f"{seconds:.1f}s {work}" for work, seconds in works) or "no thread could be measured"


class BusyEpisodes:
    """Measures the process between two calls of :meth:`sample` and answers each busy episode that ended."""

    def __init__(self) -> None:
        self._at: float | None = None
        self._process_cpu = 0.0
        self._threads: dict[int, float] = {}
        self._episode: _BusyEpisode | None = None

    def sample(
        self, now: float, process_cpu: float, loop: asyncio.AbstractEventLoop | None, loop_thread_id: int | None
    ) -> _BusyEpisode | None:
        """Take one sample; the episode that ended with it when it is long enough to be logged, else ``None``."""
        before, spent = self._at, process_cpu - self._process_cpu
        self._at, self._process_cpu = now, process_cpu
        if before is None or now <= before:
            return None
        episode = self._episode
        if spent < BUSY_CORE_SHARE * (now - before):
            if episode is None or now - episode.last_busy < BUSY_EPISODE_GAP_SECONDS:
                return None
            self._episode, self._threads = None, {}
            lasted = episode.last_busy - episode.started
            # Short bursts with pauses between them are no episode: the core was mostly free.
            long_enough = lasted >= BUSY_EPISODE_SECONDS and episode.process_cpu >= BUSY_CORE_SHARE * lasted
            return episode if long_enough else None
        if episode is None:
            episode = self._episode = _BusyEpisode(started=before, last_busy=now)
        episode.last_busy = now
        episode.process_cpu += spent
        self._add_works(episode, loop, loop_thread_id)
        return None

    def _add_works(
        self, episode: _BusyEpisode, loop: asyncio.AbstractEventLoop | None, loop_thread_id: int | None
    ) -> None:
        known, self._threads = self._threads, _thread_cpu_seconds()
        frames = sys._current_frames()
        for ident, seconds in self._threads.items():
            used = seconds - known.get(ident, seconds)
            if used <= 0:
                continue
            work = _task_name(loop) if loop is not None and ident == loop_thread_id else _work_of(frames.get(ident))
            episode.works[work] = episode.works.get(work, 0.0) + used


class EventLoopWatchdog:
    """Detect and report event-loop stalls for one asyncio loop."""

    def __init__(
        self,
        *,
        threshold_seconds: float = 2.0,
        interval_seconds: float = 0.5,
        redump_interval_seconds: float = 30.0,
        name: str = "web",
    ) -> None:
        self.threshold = max(0.1, float(threshold_seconds))
        self.interval = max(0.05, float(interval_seconds))
        self.redump_interval = max(self.threshold, float(redump_interval_seconds))
        self.name = name
        self._last_beat = time.monotonic()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._loop_thread_id: int | None = None
        self._heartbeat_task: asyncio.Task | None = None
        self._sampler_thread: threading.Thread | None = None
        self._stop_event = threading.Event()
        # Sampler-side stall bookkeeping (only touched by the sampler thread).
        self._stall_started_at: float | None = None
        self._last_dump_at = 0.0
        self._busy = BusyEpisodes()

    # ── lifecycle ────────────────────────────────────────────────────────

    def start(self) -> None:
        """Start the watchdog on the currently running event loop."""
        if self._heartbeat_task is not None and not self._heartbeat_task.done():
            return
        self._loop = asyncio.get_running_loop()
        self._loop_thread_id = threading.get_ident()
        self._last_beat = time.monotonic()
        self._stop_event.clear()
        self._heartbeat_task = asyncio.get_running_loop().create_task(
            self._heartbeat(), name=f"loop-watchdog-heartbeat-{self.name}"
        )
        self._sampler_thread = threading.Thread(
            target=self._sampler,
            name=f"loop-watchdog-{self.name}",
            daemon=True,
        )
        self._sampler_thread.start()
        _register_sigusr1_dump()
        _register_collection_timer()
        logger.info(
            "Event-loop watchdog started (name=%s, threshold=%.1fs, interval=%.2fs)",
            self.name,
            self.threshold,
            self.interval,
        )

    def stop(self) -> None:
        """Stop the watchdog (lifespan teardown). Never raises.

        Bounded, not instantaneous: joining the sampler thread can wait up
        to ``interval * 4`` (2 s at the default 0.5 s interval) so a stop
        racing a sampler wake-up still ends with the thread reaped. The
        sampler wakes at least once per ``interval``, so in practice the
        join returns within one interval.
        """
        self._stop_event.set()
        task = self._heartbeat_task
        self._heartbeat_task = None
        if task is not None and not task.done():
            task.cancel()
        thread = self._sampler_thread
        self._sampler_thread = None
        if thread is not None and thread.is_alive():
            with contextlib.suppress(Exception):
                thread.join(timeout=self.interval * 4)

    # ── loop side: heartbeat + post-stall report ────────────────────────

    async def _heartbeat(self) -> None:
        while not self._stop_event.is_set():
            before = time.monotonic()
            self._last_beat = before
            try:
                await asyncio.sleep(self.interval)
            except asyncio.CancelledError:
                return
            # How much later than requested did we actually wake up? That
            # excess is time during which THIS loop could not schedule
            # anything — including the /api/health short-circuit.
            lag = time.monotonic() - before - self.interval
            if lag >= self.threshold and self._loop is not None:
                # The diagnostic must never kill the heartbeat: a crashed
                # heartbeat task would silently disable the watchdog for the
                # rest of the process lifetime.
                try:
                    logger.warning(
                        "Event loop '%s' stalled for %.1fs (threshold %.1fs). %s",
                        self.name,
                        lag,
                        self.threshold,
                        _summarize_tasks(self._loop),
                    )
                except Exception:
                    logger.debug("Loop-lag report failed", exc_info=True)

    # ── sampler side: in-stall stack capture ────────────────────────────

    def _report_busy(self) -> None:
        """#7318: one line per busy episode, at its end. Never raises: the stall dumps go on without it."""
        try:
            ended = self._busy.sample(time.monotonic(), time.process_time(), self._loop, self._loop_thread_id)
            if ended is not None:
                logger.warning(
                    "Process of event loop '%s' was busy for %.0fs (%.0fs of CPU). Most CPU: %s",
                    self.name,
                    ended.last_busy - ended.started,
                    ended.process_cpu,
                    ended.line(),
                )
        except Exception:
            logger.debug("Busy episode report failed", exc_info=True)

    def _sampler(self) -> None:
        while not self._stop_event.wait(self.interval):
            self._report_busy()
            staleness = time.monotonic() - self._last_beat
            if staleness < self.threshold + self.interval:
                # Healthy (the +interval grace absorbs scheduler jitter of a
                # busy-but-live loop). Close any open stall episode.
                if self._stall_started_at is not None:
                    logger.warning(
                        "Event loop '%s' recovered after a ~%.1fs stall",
                        self.name,
                        time.monotonic() - self._stall_started_at,
                    )
                    self._stall_started_at = None
                continue

            now = time.monotonic()
            first_dump = self._stall_started_at is None
            if first_dump:
                self._stall_started_at = self._last_beat
            if not first_dump and (now - self._last_dump_at) < self.redump_interval:
                continue
            self._last_dump_at = now

            stack = (
                _format_loop_thread_stack(self._loop_thread_id)
                if self._loop_thread_id is not None
                else "<loop thread unknown>"
            )
            logger.warning(
                "Event loop '%s' has been BLOCKED for %.1fs (no heartbeat). %s "
                "Current stack of the event-loop thread:\n%s",
                self.name,
                staleness,
                _collection_note(),
                stack,
            )


_watchdogs: dict[str, EventLoopWatchdog] = {}


def start_loop_watchdog(name: str, *, threshold_seconds: float | None = None) -> EventLoopWatchdog | None:
    """Start (or return) the named watchdog on the running loop.

    Reads enablement + threshold from settings; *threshold_seconds* lowers it for
    one role (the worker reports every stall of 1 s or more, #6288). Returns
    ``None`` when the watchdog is disabled. Must be called from inside the
    target event loop.
    """
    from app.core.config import settings

    if not settings.event_loop_watchdog_enabled:
        return None
    watchdog = _watchdogs.get(name)
    if watchdog is None:
        threshold = settings.event_loop_stall_threshold_seconds
        if threshold_seconds is not None:
            threshold = min(threshold, threshold_seconds)
        watchdog = EventLoopWatchdog(threshold_seconds=threshold, name=name)
        _watchdogs[name] = watchdog
    watchdog.start()
    return watchdog


def stop_loop_watchdog(name: str) -> None:
    """Stop the named watchdog if it is running."""
    watchdog = _watchdogs.pop(name, None)
    if watchdog is not None:
        watchdog.stop()
