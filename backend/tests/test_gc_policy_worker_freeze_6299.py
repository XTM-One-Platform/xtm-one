# SPDX-License-Identifier: Apache-2.0

"""#6299: the worker's garbage collection policy never pins the garbage of its passes.

On ctem.one (20 Dec 2026) the single worker's working set climbed from about 1.9 GB towards its 6 GiB limit
after every boot, with #6300 deployed. Its policy froze the heap at the end of any slow collection, young ones
included: every object alive at that instant, the rows and reads of the CTEM pass in flight among them, moved
to the permanent generation. Dead once the pass ended, they stayed there: the worker thaws under memory
pressure only (#6163), and its first memory thaw found 3,052,698 unreachable objects after 74 freezes.

A process without an interval thaw now freezes after a full collection only. The soak runs the real collector
in a process of its own, as the worker does, over many passes, and asserts a flat traced heap.
"""

from __future__ import annotations

import json
import subprocess
import sys
import textwrap
from pathlib import Path
from typing import Any

from app.core.gc_policy import GcPolicy

BACKEND_DIR = Path(__file__).resolve().parents[1]


class _Collector:
    """The ``gc`` calls the policy makes (``freeze`` only matters here)."""

    def __init__(self) -> None:
        self.callbacks: list[Any] = []
        self.freezes = 0

    def get_threshold(self) -> tuple[int, ...]:
        return (2000, 10, 10)

    def set_threshold(self, *_values: int) -> None:
        return None

    def freeze(self) -> None:
        self.freezes += 1


def _policy(thaw_interval_seconds: float) -> tuple[GcPolicy, _Collector, list[float]]:
    cpu = [0.0]
    collector = _Collector()
    policy = GcPolicy(
        "test",
        freeze_after_seconds=0.1,
        thaw_interval_seconds=thaw_interval_seconds,
        collector=collector,
        clock=lambda: 0.0,
        cpu_clock=lambda: cpu[0],
        memory=lambda: None,
    )
    policy.install()
    return policy, collector, cpu


def _slow(policy: GcPolicy, cpu: list[float], generation: int) -> None:
    policy.on_collection("start", {"generation": generation})
    cpu[0] += 0.5
    policy.on_collection("stop", {"generation": generation, "collected": 0, "uncollectable": 0})


def test_without_an_interval_thaw_a_slow_young_collection_freezes_nothing() -> None:
    policy, collector, cpu = _policy(thaw_interval_seconds=0)
    _slow(policy, cpu, generation=0)
    _slow(policy, cpu, generation=1)
    assert collector.freezes == 0 and policy.freezes == 0


def test_without_an_interval_thaw_a_slow_full_collection_still_freezes() -> None:
    policy, collector, cpu = _policy(thaw_interval_seconds=0)
    _slow(policy, cpu, generation=2)
    assert collector.freezes == 1 and policy.freezes == 1


def test_with_an_interval_thaw_a_slow_young_collection_still_freezes() -> None:
    """The web processes (#4152) keep their behaviour: their interval thaw reclaims what a young freeze pinned."""
    policy, collector, cpu = _policy(thaw_interval_seconds=1800)
    _slow(policy, cpu, generation=0)
    assert collector.freezes == 1


_SOAK = textwrap.dedent(
    """
    import gc
    import json
    import tracemalloc

    from app.core.gc_policy import GcPolicy

    #: CTEM passes the soak runs, and what one builds then drops (rows and reads, cyclic as ORM rows are).
    PASSES = 120
    ROWS = 10_000
    SCRATCH = 15_000


    class Row:
        def __init__(self, n):
            self.state = {"obj": self, "n": n}


    class Node:
        __slots__ = ("me", "pad", "__weakref__")

        def __init__(self):
            self.me = self
            self.pad = (0,) * 8


    # The worker's settings: a young generation of 10,000, a 1 ms floor so that every collection of this
    # machine counts as slow, no interval thaw and no memory pressure (no thaw at all during the soak).
    policy = GcPolicy("worker", young_threshold=10_000, freeze_after_seconds=0.001, thaw_interval_seconds=0,
                      memory=lambda: (1, 100))
    policy.install()
    policy.freeze_startup_heap()
    startup = gc.get_freeze_count()
    kept = []
    traced = []
    frozen = []
    tracemalloc.start()
    for number in range(PASSES):
        rows = [Row(n) for n in range(ROWS)]
        scratch = [Node() for _ in range(SCRATCH)]
        kept.append(Row(-number))
        kept = kept[-20:]  # what a pass legitimately keeps: bounded
        del rows, scratch
        if number % 30 == 29:
            traced.append(tracemalloc.get_traced_memory()[0])
            frozen.append(gc.get_freeze_count() - startup)
    tracemalloc.stop()
    policy.stop()
    gc.unfreeze()
    pinned = gc.collect()
    print(json.dumps({"traced": traced, "frozen": frozen, "pinned": pinned, "freezes": policy.freezes}))
    """
)


def test_the_worker_heap_stays_flat_over_many_passes() -> None:
    """The regression guard of #6299: on main the traced heap grew with every pass (25, 43, 60, 89 MB)."""
    done = subprocess.run(  # noqa: S603 - our own interpreter, a fixed script
        [sys.executable, "-c", _SOAK], cwd=BACKEND_DIR, capture_output=True, text=True, timeout=300
    )
    assert done.returncode == 0, done.stderr[-2000:]
    seen = json.loads(done.stdout.strip().splitlines()[-1])
    traced, frozen = seen["traced"], seen["frozen"]
    # Flat after warm-up: the last reading is no larger than the first (one pass in flight at most).
    assert traced[-1] <= traced[0] * 1.2, seen
    # What stays frozen stops growing: the second half of the soak freezes almost nothing more.
    assert frozen[-1] - frozen[1] <= 50_000, seen
    # The dead objects a whole collection finds at the end are the few passes the young collections have not
    # reached yet, never the soak's history (684,641 on main after 120 passes, growing with every pass).
    assert seen["pinned"] <= 200_000, seen
