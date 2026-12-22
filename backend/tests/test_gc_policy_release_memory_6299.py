# SPDX-License-Identifier: Apache-2.0

"""#6299: the memory the worker freed goes back to the system instead of staying in the C library's heaps.

On the ctem.one worker (22 Dec 2026) three heap censuses per process over six hours showed no type growing while the
container climbed from 5.2 GB to its 6 GiB limit: the memory was freed and never returned.
"""

from __future__ import annotations

import asyncio
import subprocess
import sys
import threading
from typing import Any

import pytest

from app.core.gc_policy import MEMORY_RELEASE_INTERVAL_SECONDS, MEMORY_THAW_SPACING_SECONDS, GcPolicy


class _Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


class _Collector:
    """The ``gc`` calls the policy makes; ``collect`` runs the callbacks as the collector does."""

    def __init__(self) -> None:
        self.callbacks: list[Any] = []

    def isenabled(self) -> bool:
        return True

    def disable(self) -> None:
        return None

    enable = freeze = unfreeze = disable

    def get_threshold(self) -> tuple[int, ...]:
        return (2000, 10, 10)

    def set_threshold(self, *_values: int) -> None:
        return None

    def collect(self) -> int:
        for phase in ("start", "stop"):
            for callback in list(self.callbacks):
                callback(phase, {"generation": 2})
        return 0


class _Release:
    """Stands for ``malloc_trim``: counts its calls, and how many whole-heap collections had run at each."""

    def __init__(self) -> None:
        self.policy: GcPolicy | None = None
        self.thaws_seen: list[int] = []

    def __call__(self) -> bool:
        self.thaws_seen.append(self.policy.thaws if self.policy is not None else 0)
        return True


def _policy(release: Any, *, used: int = 10, interval: float = 0) -> tuple[GcPolicy, _Clock]:
    wall = _Clock()
    policy = GcPolicy(
        "worker",
        thaw_interval_seconds=interval,
        collector=_Collector(),
        clock=wall,
        cpu_clock=_Clock(),
        memory=lambda: (used, 100),
        release=release,
    )
    return policy, wall


def test_a_process_without_an_interval_thaw_releases_on_a_fixed_cadence() -> None:
    release = _Release()
    policy, wall = _policy(release)
    policy.install()
    policy.maintain()
    wall.now = MEMORY_RELEASE_INTERVAL_SECONDS - 1
    policy.maintain()
    assert release.thaws_seen == []
    wall.now += 1
    policy.maintain()
    policy.maintain()
    assert len(release.thaws_seen) == 1


def test_a_memory_thaw_releases_what_it_freed() -> None:
    release = _Release()
    policy, wall = _policy(release, used=95)
    release.policy = policy
    policy.install()
    policy.pressure_skips = 1
    wall.now = MEMORY_THAW_SPACING_SECONDS
    policy.maintain()
    # After the collection, never before: one thaw had run.
    assert release.thaws_seen == [1]


def test_a_process_with_an_interval_thaw_releases_under_memory_pressure_only() -> None:
    release = _Release()
    policy, wall = _policy(release, interval=1_000_000)
    policy.install()
    wall.now = MEMORY_RELEASE_INTERVAL_SECONDS * 5
    policy.maintain()
    assert release.thaws_seen == []


def test_the_release_line_gives_the_resident_set_before_and_after(caplog: Any) -> None:
    policy, wall = _policy(lambda: True)
    readings = iter([2318 * 1048576, 1500 * 1048576])
    policy._resident = lambda: next(readings)
    with caplog.at_level("INFO", logger="app.gc_policy"):
        policy._give_back(wall.now, "periodic")
    assert "process resident 2318 MiB before, 1500 MiB after" in caplog.records[-1].getMessage()


def test_a_release_that_fails_leaves_the_next_one_free_to_run() -> None:
    def broken() -> bool:
        raise OSError("no such call")

    policy, wall = _policy(broken)
    policy._give_back(wall.now, "periodic")
    assert policy._releasing is False


async def test_on_a_loop_the_release_runs_off_the_loop_thread_one_at_a_time() -> None:
    entered, finish = threading.Event(), threading.Event()
    threads: list[int] = []

    def release() -> bool:
        threads.append(threading.get_ident())
        entered.set()
        return finish.wait(10)

    policy, wall = _policy(release)
    policy.install(asyncio.get_running_loop())
    try:
        policy._give_back(wall.now, "periodic")
        assert await asyncio.to_thread(entered.wait, 10)
        policy._give_back(wall.now, "periodic")
        finish.set()
        for _ in range(500):
            if not policy._releasing:
                break
            await asyncio.sleep(0.01)
    finally:
        finish.set()
        policy.stop()
    assert len(threads) == 1
    assert threads[0] != threading.get_ident()


_SOAK = """
from app.core.gc_policy import process_resident_bytes
from app.core.process_memory import release_freed_memory

MIB = 1048576
live = {}
held = []
for turn in range(6):
    # Sized at run time: a constant expression would be one shared object, not fifty thousand.
    fill = bytes([65 + turn])
    burst = [fill * 3000 for _ in range(50_000)]
    # One block in a hundred outlives its burst, so the heap's top never comes free by itself.
    live[turn % 2] = burst[::100]
    del burst
    before = process_resident_bytes() / MIB
    if not release_freed_memory():
        print("unsupported" if turn == 0 else "nothing")
        break
    held.append((before, process_resident_bytes() / MIB))
else:
    print(" ".join(f"{b:.1f}:{a:.1f}" for b, a in held))
"""


def test_soak_the_resident_set_stays_flat_over_bursts_that_pin_their_heap() -> None:
    if not sys.platform.startswith("linux"):
        pytest.skip("malloc_trim is a glibc call")
    argv = [sys.executable, "-c", _SOAK]
    done = subprocess.run(argv, capture_output=True, text=True, timeout=120, check=True)  # noqa: S603
    out = done.stdout.strip()
    if out == "unsupported":
        pytest.skip("this C library has no malloc_trim")
    turns = [tuple(float(value) for value in pair.split(":")) for pair in out.split()]
    assert len(turns) == 6
    # Each burst is about 150 MiB: the release gives most of it back, and no turn leaves more than the first did.
    assert all(before - after > 75 for before, after in turns), turns
    assert turns[-1][1] - turns[0][1] < 30, turns
