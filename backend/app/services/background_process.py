# SPDX-License-Identifier: Apache-2.0

"""The worker's background work in a process of its own, so it gets a CPU of its own (#6221).

The SAQ worker runs the agent jobs, the orchestration reconciler and, since #4191, the CTEM background
passes, the signal inbox drain and the scheduled organization syncs (:func:`background_role.run_worker_loops`).
All of it shared one Python process, so one interpreter lock: on ctem.one (19 Dec 2026) the worker container
was given 2 CPUs, its throttling fell to zero, and the process still used exactly one CPU while the new-signal
recheck decided 0 rows in 11 passes out of 11. A second CPU does nothing for one interpreter.

When the container grants two CPUs or more, the worker now spawns one child process that runs
:func:`background_role.run_worker_loops` and nothing else (:func:`supervise`); the SAQ process keeps the jobs.
The two never share memory: the background work speaks to the rest of the platform through the database and
Redis only (the heartbeat, the pass locks and the pass outcomes), as it already did with the web processes.

* ``BACKGROUND_WORK_PROCESS=auto`` (default): a child when the container grants 2 CPUs or more, in the SAQ
  process otherwise, as before; ``on``: always a child; ``off``: always in the SAQ process.
* A child that dies is started again after :data:`RESTART_BACKOFF_SECONDS` (doubling to
  :data:`RESTART_BACKOFF_MAX_SECONDS`); while it is down its heartbeat lapses and the web processes take
  the work over after the heartbeat's TTL, as for a worker that died.
* At the worker's stop the child gets SIGTERM, ends its loops (which clears the heartbeat at once) and is
  killed if it has not ended within :data:`STOP_SECONDS`. A child never outlives the worker
  (:func:`app.core.worker_process.exit_with_parent`).

#6288 slice 2: the work is split across children sized from the container's CPUs (:func:`plan`): one child runs
the CTEM passes' cycle, the due syncs and the heartbeat, and ``CPUs - 1`` children (at most
:data:`MAX_INBOX_PROCESSES`) drain the signal inbox side by side (its claim is ``SKIP LOCKED``). A burst of
deliveries (an OpenCTI stream of thousands of events) then never holds the interpreter that decides the
new-signal recheck, and neither holds the SAQ process's loop.

Each child opens its own database pool: every process counts in ``(DB_POOL_SIZE + DB_MAX_OVERFLOW)`` against
PostgreSQL's ``max_connections``.

#6297: ``auto`` reads the CPUs from the container's CPU quota only. A worker with no CPU limit (the Helm chart's
default) keeps the work in the SAQ process, as before #6221: the host's CPUs say nothing about what the pod may
use, and on a 1Gi pod they spawned up to five interpreters that were OOMKilled. Every child is a full interpreter,
so the split is also bounded by the container's memory limit (:func:`container_memory_limit`): the SAQ process
and its children each count :data:`MEMORY_PER_PROCESS_BYTES` against it, and ``auto`` starts children only when
the two of the passes and the inbox fit beside the SAQ process.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import math
import multiprocessing
import os
import signal
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any, Protocol

logger = logging.getLogger(__name__)

#: The CPUs a container must grant for ``auto`` to start the child.
MIN_CPUS = 2
#: How often the supervisor checks that the child is alive.
CHECK_SECONDS = 5.0
#: The first wait before a dead child is started again; doubles on each death in a row.
RESTART_BACKOFF_SECONDS = 5.0
#: The longest wait between two starts of a child that keeps dying.
RESTART_BACKOFF_MAX_SECONDS = 300.0
#: A child alive this long resets the back-off.
HEALTHY_SECONDS = 300.0
#: How long the child has to end its loops after SIGTERM before it is killed.
STOP_SECONDS = 15.0
#: #6288 slice 2: the most signal inbox drain children one worker starts, whatever its CPUs (each holds a pool).
MAX_INBOX_PROCESSES = 4
#: #6297: the memory one worker process (the SAQ process or a child) is counted for against the container's limit.
MEMORY_PER_PROCESS_BYTES = 512 * 1024 * 1024
#: #6297: a cgroup v1 memory limit at or above this reads as no limit (the kernel writes a page-rounded 2**63).
_NO_MEMORY_LIMIT_FROM = 1 << 60

_CGROUP_V2_CPU_MAX = "/sys/fs/cgroup/cpu.max"
_CGROUP_V1_QUOTA = "/sys/fs/cgroup/cpu/cpu.cfs_quota_us"
_CGROUP_V1_PERIOD = "/sys/fs/cgroup/cpu/cpu.cfs_period_us"
_CGROUP_V2_MEMORY_MAX = "/sys/fs/cgroup/memory.max"
_CGROUP_V1_MEMORY_LIMIT = "/sys/fs/cgroup/memory/memory.limit_in_bytes"


def _cpu_quota() -> float | None:
    """The container's CPU quota in CPUs, or None when it sets none (cgroup v2, then v1)."""
    try:
        raw_quota, raw_period = Path(_CGROUP_V2_CPU_MAX).read_text().split()[:2]
        return None if raw_quota == "max" else int(raw_quota) / int(raw_period)
    except (OSError, ValueError):
        try:
            v1_quota = int(Path(_CGROUP_V1_QUOTA).read_text())
            v1_period = int(Path(_CGROUP_V1_PERIOD).read_text())
            return v1_quota / v1_period if v1_quota > 0 and v1_period > 0 else None
        except (OSError, ValueError):
            return None


def container_cpus() -> int:
    """The CPUs this process may use: the host's, capped by the container's CPU quota when it sets one."""
    available = os.process_cpu_count() or 1
    quota = _cpu_quota()
    if quota is not None:
        available = min(available, math.ceil(quota))
    return max(1, available)


def quota_cpus() -> int | None:
    """#6297: the CPUs the container's CPU quota grants (capped by the host's), or None when it sets no quota."""
    quota = _cpu_quota()
    if quota is None:
        return None
    return max(1, min(os.process_cpu_count() or 1, math.ceil(quota)))


def container_memory_limit() -> int | None:
    """#6297: the container's memory limit in bytes (cgroup v2, then v1), or None when it sets none."""
    try:
        raw = Path(_CGROUP_V2_MEMORY_MAX).read_text().strip()
        return None if raw == "max" else int(raw)
    except (OSError, ValueError):
        try:
            limit = int(Path(_CGROUP_V1_MEMORY_LIMIT).read_text().strip())
        except (OSError, ValueError):
            return None
        return None if limit <= 0 or limit >= _NO_MEMORY_LIMIT_FROM else limit


def memory_children(memory_bytes: int | None) -> int | None:
    """#6297: the children a memory limit leaves room for beside the SAQ process, or None with no limit. Pure."""
    if memory_bytes is None:
        return None
    return max(0, memory_bytes // MEMORY_PER_PROCESS_BYTES - 1)


def mode() -> str:
    """``BACKGROUND_WORK_PROCESS``: ``auto``, ``on`` or ``off``; anything else reads as ``auto``."""
    from app.core.config import settings

    value = str(getattr(settings, "background_work_process", "auto") or "auto").strip().lower()
    return value if value in ("auto", "on", "off") else "auto"


def wanted(cpus: int | None = None, setting: str | None = None, memory_bytes: int | None = None) -> bool:
    """Whether the background work runs in child processes: ``on``, or ``auto`` when the container allows it.

    ``auto`` (#6297) needs a CPU quota of :data:`MIN_CPUS` CPUs or more (*cpus*, read from the container's quota
    when not given: no quota means no child) and, under a memory limit (*memory_bytes*, read from the container
    when *cpus* is not given), room for the two children of the passes and the inbox beside the SAQ process.

    ``auto`` under the test runner keeps the work in the calling process: a test that starts the worker
    never spawns a real child (which would wait for a database the test does not have).
    """
    chosen = setting if setting is not None else mode()
    if chosen == "on":
        return True
    if chosen == "off":
        return False
    if setting is None and "pytest" in sys.modules:
        return False
    if cpus is None:
        cpus = quota_cpus()
        if memory_bytes is None:
            memory_bytes = container_memory_limit()
    if cpus is None or cpus < MIN_CPUS:
        return False
    room = memory_children(memory_bytes)
    return room is None or room >= 2


def plan(cpus: int | None = None, memory_bytes: int | None = None) -> list[frozenset[str]]:
    """#6288 slice 2: the parts of the background work each child runs, sized from *cpus*. Pure.

    One child for the passes (:data:`background_role.PASSES`, which holds the heartbeat), then ``cpus - 1``
    children for the signal inbox, at least one and at most :data:`MAX_INBOX_PROCESSES`: the first
    (:data:`background_role.INBOX`) keeps the ``signal_inbox`` pass-run record, the others
    (:data:`background_role.INBOX_SIDE`) drain beside it untracked. The SAQ process keeps the jobs and the
    reconciler. #6297: under a memory limit (*memory_bytes*) the inbox children are also bounded by
    :func:`memory_children`, never below one.
    """
    from app.services.background_role import INBOX, INBOX_SIDE, PASSES

    available = cpus if cpus is not None else container_cpus()
    inbox = min(MAX_INBOX_PROCESSES, max(1, available - 1))
    room = memory_children(memory_bytes)
    if room is not None:
        inbox = max(1, min(inbox, room - 1))
    return [frozenset({PASSES}), frozenset({INBOX}), *[frozenset({INBOX_SIDE}) for _ in range(inbox - 1)]]


def next_backoff(previous: float, alive_seconds: float) -> float:
    """The wait before the next start of a child that ended after *alive_seconds*. Pure.

    A child that lived :data:`HEALTHY_SECONDS` or more starts again after :data:`RESTART_BACKOFF_SECONDS`;
    one that died sooner doubles the last wait, up to :data:`RESTART_BACKOFF_MAX_SECONDS`.
    """
    if alive_seconds >= HEALTHY_SECONDS or previous <= 0:
        return RESTART_BACKOFF_SECONDS
    return min(RESTART_BACKOFF_MAX_SECONDS, previous * 2)


class ChildProcess(Protocol):
    """What the supervisor uses of a process (``multiprocessing.Process``)."""

    @property
    def pid(self) -> int | None: ...

    @property
    def exitcode(self) -> int | None: ...

    def start(self) -> None: ...

    def is_alive(self) -> bool: ...

    def terminate(self) -> None: ...

    def kill(self) -> None: ...

    def join(self, timeout: float | None = None) -> None: ...


def _child_name(parts: frozenset[str]) -> str:
    return "xtmone-background-" + "-".join(sorted(parts))


def _new_child(parts: frozenset[str] | None = None) -> ChildProcess:
    context = multiprocessing.get_context("spawn")
    chosen = tuple(sorted(parts)) if parts else ()
    name = _child_name(parts) if parts else "xtmone-background-work"
    return context.Process(target=child_main, args=(chosen,), name=name, daemon=False)


async def _stop(child: ChildProcess) -> None:
    """SIGTERM, then kill once :data:`STOP_SECONDS` have passed; the joins run off the event loop."""
    if not child.is_alive():
        return
    child.terminate()
    await asyncio.to_thread(child.join, STOP_SECONDS)
    if child.is_alive():
        logger.warning("Background work process %s did not stop within %.0f s: killed", child.pid, STOP_SECONDS)
        child.kill()
        await asyncio.to_thread(child.join, STOP_SECONDS)


async def supervise_all(cpus: int | None = None) -> None:
    """#6288 slice 2: one :func:`supervise` per child of :func:`plan`, until cancelled (the worker's stop).

    #6297: sized from the container's CPU quota when it sets one (the host's CPUs otherwise, for ``on``) and
    bounded by its memory limit.
    """
    if cpus is None:
        cpus = quota_cpus() or container_cpus()
    layout = plan(cpus, container_memory_limit())
    logger.info(
        "Background work split across %d process(es): %s", len(layout), ", ".join(_child_name(p) for p in layout)
    )
    supervisors = [
        asyncio.create_task(supervise(parts=parts), name=f"supervise-{_child_name(parts)}-{index}")
        for index, parts in enumerate(layout)
    ]
    try:
        await asyncio.gather(*supervisors)
    finally:
        for task in supervisors:
            task.cancel()
        await asyncio.gather(*supervisors, return_exceptions=True)


async def supervise(
    new_child: Callable[[], ChildProcess] | None = None,
    clock: Callable[[], float] | None = None,
    sleep: Callable[[float], Any] = asyncio.sleep,
    parts: frozenset[str] | None = None,
) -> None:
    """Run the background work (or its *parts*) in a child process, started again whenever it dies, until cancelled.

    Cancelled at the worker's stop: the child is stopped (:func:`_stop`) before the cancellation goes on.
    """
    make_child = new_child or (lambda: _new_child(parts))
    now = clock or asyncio.get_running_loop().time
    backoff = 0.0
    child: ChildProcess | None = None
    try:
        while True:
            child = make_child()
            await asyncio.to_thread(child.start)
            started = now()
            logger.info("Background work %s runs in process %s", sorted(parts) if parts else "(all)", child.pid)
            while child.is_alive():
                await sleep(CHECK_SECONDS)
            alive = now() - started
            backoff = next_backoff(backoff, alive)
            logger.error(
                "Background work process %s ended (exit code %s) after %.0f s; started again in %.0f s",
                child.pid,
                child.exitcode,
                alive,
                backoff,
            )
            child = None
            await sleep(backoff)
    finally:
        if child is not None:
            await asyncio.shield(_stop(child))


def child_main(parts: tuple[str, ...] = ()) -> None:
    """The child's entry point: the process set up as the worker sets itself up, then the background loops
    (only *parts* of them when given, #6288 slice 2)."""
    from app.core.worker_process import exit_with_parent

    exit_with_parent("background-work-parent-watch")
    asyncio.run(_child(frozenset(parts)))


async def _child(parts: frozenset[str] = frozenset()) -> None:
    from app.core.config import settings
    from app.core.logging import setup_logging

    setup_logging(debug=settings.debug, log_level=settings.log_level, log_format=settings.log_format)

    import app.models  # noqa: F401
    from app.core.executor import configure_default_executor
    from app.core.gc_policy import freeze_startup_heap, install_gc_policy
    from app.core.loop_watchdog import start_loop_watchdog
    from app.core.schema_readiness import wait_for_schema_head
    from app.services.background_role import ALL_PARTS, PASSES, run_worker_loops

    chosen = parts or ALL_PARTS
    configure_default_executor("xtmone-background")
    start_loop_watchdog("background" if PASSES in chosen else "background-inbox")
    install_gc_policy("worker")

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        with contextlib.suppress(NotImplementedError, RuntimeError):
            loop.add_signal_handler(sig, stop.set)
    if not await wait_for_schema_head(stop=stop):
        return
    refresher = await _prime_process_state()
    freeze_startup_heap()
    work = asyncio.create_task(run_worker_loops(chosen), name="background-work")
    stopper = asyncio.create_task(stop.wait(), name="background-work-stop")
    await asyncio.wait({work, stopper}, return_when=asyncio.FIRST_COMPLETED)
    stopper.cancel()
    refresher.cancel()
    if not work.done():
        work.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await work
    with contextlib.suppress(asyncio.CancelledError):
        await refresher


async def _prime_process_state() -> asyncio.Task[None]:
    """Load the per-process state the worker's startup loads, and keep it current.

    A spawned interpreter starts from the environment and the defaults only: the security options stored in
    Settings (trusted CA certificates included), the vault providers connected in the UI (a ``vault://`` secret
    an integration pass reveals) and the model catalog are read here as ``worker.startup`` reads them, then
    :func:`run_security_options_refresh_loop` keeps them in step with the database like in every web and worker
    process. A failed read leaves the environment and the defaults in force until the next refresh.
    """
    from app.llm.model_catalog import refresh_model_catalog
    from app.services.security_options import refresh_security_options_cache, run_security_options_refresh_loop
    from app.services.vault.store import refresh_vault_providers

    try:
        await refresh_security_options_cache()
    except Exception:
        logger.exception("Could not read the security options in the background-work process; the next refresh retries")
    try:
        await refresh_vault_providers()
    except Exception:
        logger.exception("Could not read the vault providers in the background-work process; the next refresh retries")
    try:
        await refresh_model_catalog()
    except Exception:
        logger.exception("Could not read the model catalog in the background-work process; the next refresh retries")
    return asyncio.create_task(run_security_options_refresh_loop(), name="background-work-security-options")
