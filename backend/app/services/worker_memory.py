# SPDX-License-Identifier: Apache-2.0

"""Memory admission control of the worker process (#5703).

The worker took every job and every run its slots allowed, whatever its memory: at its 2 GiB
container limit the kernel killed it (OOMKilled), every run in flight was resumed by the next
worker at once, and the same peak killed it again about every five minutes while the assignment
queue starved.

This module lets the worker stop taking new work before the limit, without refusing any:

* :func:`limit_bytes` reads the container's memory limit from the cgroup (v2 ``memory.max``,
  v1 ``memory.limit_in_bytes``); ``None`` when no limit is set or readable (a laptop, a VM), and
  admission then never pauses: the behaviour of a deployment without a limit is unchanged.
* :func:`used_bytes` reads the cgroup's working set: what it charges (``memory.current`` /
  ``usage_in_bytes``) less its inactive file cache (``inactive_file`` / ``total_inactive_file`` of
  ``memory.stat``), the figure the kubelet uses, since the kernel reclaims that cache before an OOM
  kill; else the process's resident set (``VmRSS``).
* :func:`admits` says whether the worker may claim new work now: it stops above
  ``WORKER_MEMORY_SOFT_LIMIT_PERCENT`` of the limit (70 by default) and resumes only below
  ``WORKER_MEMORY_RESUME_PERCENT`` (60 by default), so it does not flap on the threshold. What
  already runs keeps running; what is queued waits in the queue, never dropped.
* :func:`ramp_limit` spreads the claims of the first ``WORKER_CLAIM_RAMP_SECONDS`` after the
  worker started (120 by default): the runs a stopped worker left behind are resumed a few at a
  time instead of all at once, which was the peak that killed the previous worker.

The orchestration reconciler asks :func:`admits` and :func:`ramp_limit` before each claim, and the
SAQ queue asks :func:`admits` before each dequeue (``app.core.queue``). Each answer is a file read,
cached for :data:`SAMPLE_SECONDS`, never a network call.

:func:`note_start` and :func:`note_clean_stop` record the worker's restarts in Redis for the
Platform Health check ``xtm_one.worker_restarts``: a container restarted in the same pod keeps its
host name, so a start that finds the previous container's running mark still set knows that
container stopped without its shutdown step (OOMKilled or killed), and records the share of memory
it last reported.
"""

from __future__ import annotations

import logging
import os
import socket
import time
from pathlib import Path
from typing import Any

from app.core.config import settings
from app.core.utils import format_exception_message

logger = logging.getLogger(__name__)

#: Seconds an observation of the memory in use is reused before the cgroup is read again.
SAMPLE_SECONDS = 2.0
#: The cgroup files read, v2 first.
CGROUP_ROOT = Path("/sys/fs/cgroup")
_LIMIT_FILES = ("memory.max", "memory/memory.limit_in_bytes")
_USAGE_FILES = ("memory.current", "memory/memory.usage_in_bytes")
#: The ``memory.stat`` file and its inactive file cache key, per cgroup version, in the order above.
_STAT_FILES = (("memory.stat", "inactive_file"), ("memory/memory.stat", "total_inactive_file"))
#: A v1 cgroup without a limit reports a number near 2^63: anything above this is no limit.
_NO_LIMIT_ABOVE = 1 << 60

#: Redis: every worker start in the last day, scored by its time (members carry the details).
RESTARTS_KEY = "xtm:worker:restarts"
#: Redis: the running mark of this host's worker, with the memory share it last reported.
RUNNING_KEY_PREFIX = "xtm:worker:running:"
#: How long a start stays counted.
RESTARTS_KEEP_SECONDS = 24 * 3600
#: How long the running mark lives without a refresh (the presence of a worker that died silently).
RUNNING_TTL_SECONDS = 15 * 60

_started_at = time.monotonic()
_paused = False
_last_sample: tuple[float, int | None] = (0.0, None)


def _read_int(relative: str) -> int | None:
    try:
        raw = (CGROUP_ROOT / relative).read_text(encoding="utf-8").strip()
    except OSError:
        return None
    if not raw or raw == "max":
        return None
    try:
        return int(raw)
    except ValueError:
        return None


def limit_bytes() -> int | None:
    """The container's memory limit in bytes, or ``None`` when none is set or readable."""
    for relative in _LIMIT_FILES:
        value = _read_int(relative)
        if value is not None:
            return value if 0 < value < _NO_LIMIT_ABOVE else None
    return None


def _rss_bytes() -> int | None:
    try:
        for line in Path("/proc/self/status").read_text(encoding="utf-8").splitlines():
            if line.startswith("VmRSS:"):
                return int(line.split()[1]) * 1024
    except (OSError, ValueError, IndexError):
        return None
    return None


def _inactive_file_bytes(relative: str, key: str) -> int:
    """The reclaimable (inactive) file cache *relative* ``memory.stat`` reports under *key*; ``0`` unread."""
    try:
        lines = (CGROUP_ROOT / relative).read_text(encoding="utf-8").splitlines()
    except OSError:
        return 0
    for line in lines:
        name, _, raw = line.partition(" ")
        if name == key:
            try:
                return max(0, int(raw.strip()))
            except ValueError:
                return 0
    return 0


def used_bytes() -> int | None:
    """The container's working set now (charged memory less inactive file cache), else this process's
    resident set; ``None`` unread.

    The page cache the container charges is reclaimed by the kernel under pressure before any OOM kill:
    counting it would let an idle worker that read files sit above the pause threshold for ever.
    """
    for relative, (stat_relative, key) in zip(_USAGE_FILES, _STAT_FILES, strict=True):
        value = _read_int(relative)
        if value is not None:
            return max(0, value - _inactive_file_bytes(stat_relative, key))
    return _rss_bytes()


def _percent(name: str, default: int) -> int:
    try:
        value = int(getattr(settings, name, default))
    except (TypeError, ValueError):
        value = default
    return max(0, min(100, value))


def thresholds() -> tuple[int, int] | None:
    """``(pause_above, resume_below)`` in bytes, or ``None`` when admission never pauses."""
    limit = limit_bytes()
    soft = _percent("worker_memory_soft_limit_percent", 70)
    if limit is None or soft == 0:
        return None
    resume = min(_percent("worker_memory_resume_percent", 60), soft)
    return limit * soft // 100, limit * resume // 100


def _sample() -> int | None:
    global _last_sample
    at, value = _last_sample
    now = time.monotonic()
    if now - at < SAMPLE_SECONDS and at:
        return value
    value = used_bytes()
    _last_sample = (now, value)
    return value


def used_share() -> float | None:
    """The share (0 to 1) of the limit in use, or ``None`` without a limit or a reading."""
    limit = limit_bytes()
    used = _sample()
    if not limit or used is None:
        return None
    return used / limit


def admits() -> bool:
    """Whether the worker may claim new work now. Never raises: an unreadable cgroup admits."""
    global _paused
    try:
        bounds = thresholds()
        if bounds is None:
            _paused = False
            return True
        used = _sample()
        if used is None:
            return True
        pause_above, resume_below = bounds
        if not _paused and used >= pause_above:
            _paused = True
            logger.warning(
                "Worker memory at %d MiB of a %d MiB pause threshold: no new job or run is claimed until it falls "
                "below %d MiB; queued work waits, nothing is dropped (#5703)",
                used >> 20,
                pause_above >> 20,
                resume_below >> 20,
            )
        elif _paused and used < resume_below:
            _paused = False
            logger.info("Worker memory back to %d MiB: claims resume (#5703)", used >> 20)
        return not _paused
    except Exception as exc:  # admission must never stop the worker
        logger.debug("Worker memory admission not read: %s", format_exception_message(exc))
        return True


def paused() -> bool:
    """Whether admission is paused now (as last decided by :func:`admits`)."""
    return _paused


def ramp_limit(available: int) -> int:
    """*available* claim slots, spread over the first ``WORKER_CLAIM_RAMP_SECONDS`` after the start.

    At the start one slot, then a share of *available* growing with the time elapsed; past the ramp,
    *available* itself. ``0`` stays ``0``.
    """
    if available <= 0:
        return 0
    try:
        ramp = float(getattr(settings, "worker_claim_ramp_seconds", 120) or 0)
    except (TypeError, ValueError):
        ramp = 0.0
    if ramp <= 0:
        return available
    elapsed = time.monotonic() - _started_at
    if elapsed >= ramp:
        return available
    return max(1, min(available, int(available * elapsed / ramp)))


def _host() -> str:
    return os.environ.get("HOSTNAME") or socket.gethostname() or "worker"


async def note_start() -> None:
    """Record this start; one found running mark means the previous container of this host stopped
    without its shutdown step. Never raises."""
    global _started_at
    _started_at = time.monotonic()
    try:
        from app.core.redis import redis_client

        client: Any = await redis_client()
        host = _host()
        previous = await client.get(f"{RUNNING_KEY_PREFIX}{host}")
        unclean = previous is not None
        if isinstance(previous, bytes):
            previous = previous.decode("utf-8", "replace")
        now = time.time()
        member = f"{now:.3f}|{host}|{'unclean' if unclean else 'clean'}|{previous or ''}"
        await client.zadd(RESTARTS_KEY, {member: now})
        await client.zremrangebyscore(RESTARTS_KEY, 0, now - RESTARTS_KEEP_SECONDS)
        if unclean:
            logger.warning(
                "The previous worker of %s stopped without its shutdown step (OOMKilled or killed); "
                "last memory share reported: %s (#5703)",
                host,
                previous or "unknown",
            )
        await note_running()
    except Exception as exc:
        logger.debug("Worker start not recorded: %s", format_exception_message(exc))


async def note_running() -> None:
    """Refresh this host's running mark with the memory share in use. Never raises."""
    try:
        from app.core.redis import redis_client

        client: Any = await redis_client()
        share = used_share()
        await client.set(
            f"{RUNNING_KEY_PREFIX}{_host()}",
            f"{share:.2f}" if share is not None else "",
            ex=RUNNING_TTL_SECONDS,
        )
    except Exception as exc:
        logger.debug("Worker running mark not written: %s", format_exception_message(exc))


async def note_clean_stop() -> None:
    """At the shutdown step: clear the running mark, so the next start counts as clean. Never raises."""
    try:
        from app.core.redis import redis_client

        client: Any = await redis_client()
        await client.delete(f"{RUNNING_KEY_PREFIX}{_host()}")
    except Exception as exc:
        logger.debug("Worker running mark not cleared: %s", format_exception_message(exc))


async def restarts_since(seconds: float) -> tuple[int, int, float | None] | None:
    """``(starts, unclean, highest last share)`` of the worker starts in the last *seconds*; ``None``
    when Redis cannot be read."""
    try:
        from app.core.redis import redis_client

        client: Any = await redis_client()
        members = await client.zrangebyscore(RESTARTS_KEY, time.time() - seconds, "+inf")
    except Exception as exc:
        logger.debug("Worker restarts not read: %s", format_exception_message(exc))
        return None
    starts = unclean = 0
    highest: float | None = None
    for raw in members or []:
        text = raw.decode("utf-8", "replace") if isinstance(raw, bytes) else str(raw)
        parts = text.split("|")
        starts += 1
        if len(parts) >= 3 and parts[2] == "unclean":
            unclean += 1
            try:
                share = float(parts[3]) if len(parts) >= 4 and parts[3] else None
            except ValueError:
                share = None
            if share is not None:
                highest = share if highest is None else max(highest, share)
    return starts, unclean, highest
