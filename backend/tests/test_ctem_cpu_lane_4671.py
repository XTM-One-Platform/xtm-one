# SPDX-License-Identifier: Apache-2.0

"""#4671: the CPU-bound CTEM gate steps run in a lane of CPU_LANE_SIZE threads, never all at once.

On ctem.one (10 Dec 2026) a pass gathered the resolves of every row of a page at once, each in its
own thread: about 40 pure-Python threads competed for the interpreter lock and the event loop got
it back once in N switches of 5 ms (stall dumps up to 34 s, readiness 503 for minutes). The guard
runs a production-sized burst (the 40 rows of one pass) through the lane and counts the threads
inside the gate at the same time, and checks the loop keeps answering while the burst runs.
"""

from __future__ import annotations

import asyncio
import threading
import time
from functools import partial
from typing import Any

from app.services.ctem.core import cpu_lanes
from app.services.ctem.core.cpu_lanes import CPU_LANE_SIZE
from app.services.ctem.scoping import scope_gate as gate
from app.services.ctem.scoping import scope_gate_store as store

#: One pass of the production-sized burst: the rows whose resolves were gathered at once.
BURST = 40


class _Counter:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.inside = 0
        self.most = 0

    def work(self, seconds: float = 0.01) -> str:
        with self.lock:
            self.inside += 1
            self.most = max(self.most, self.inside)
        try:
            end = time.perf_counter() + seconds
            while time.perf_counter() < end:  # pure-Python CPU work, as the gate's matching
                pass
            return "done"
        finally:
            with self.lock:
                self.inside -= 1


async def test_a_burst_of_gate_work_holds_at_most_the_lane_size_of_threads() -> None:
    counter = _Counter()
    answers = await asyncio.gather(*(cpu_lanes.run_in_cpu_lane(counter.work) for _ in range(BURST)))
    assert answers == ["done"] * BURST
    assert CPU_LANE_SIZE == 2
    assert counter.most <= CPU_LANE_SIZE


async def test_the_loop_answers_while_a_burst_runs() -> None:
    counter = _Counter()
    burst = asyncio.gather(*(cpu_lanes.run_in_cpu_lane(partial(counter.work, 0.02)) for _ in range(BURST)))
    lags: list[float] = []
    while not burst.done():
        asked = time.perf_counter()
        await asyncio.sleep(0)
        lags.append(time.perf_counter() - asked)
    await burst
    # The loop got the lock back at every turn: no turn waited for a convoy of threads.
    assert max(lags) < 0.5


async def test_the_resolve_and_the_decide_go_through_the_lane(monkeypatch: Any) -> None:
    used: list[str] = []
    real = cpu_lanes.run_in_cpu_lane

    async def lane(work: Any) -> Any:
        target = getattr(work, "func", work)
        used.append(getattr(target, "__name__", "?"))
        return await real(work)

    monkeypatch.setattr(cpu_lanes, "run_in_cpu_lane", lane)
    monkeypatch.setattr(gate, "resolve", lambda *_a, **_k: "resolved")
    store._RESOLVE_MEMO.clear()
    facts = gate.SignalFacts(trigger_path="cve", lens="exposure", subject_kind="software", subject_ref="x")
    task = store._resolve_task(None, facts, None)
    assert await task == "resolved"
    assert used == ["<lambda>"]


def test_no_gate_step_starts_a_thread_outside_the_lane() -> None:
    import inspect

    assert "asyncio.to_thread(" not in inspect.getsource(store)
    # The one to_thread of the lanes' module is the lane's own.
    lanes, lane = inspect.getsource(cpu_lanes), inspect.getsource(cpu_lanes.run_in_cpu_lane)
    assert lanes.count("asyncio.to_thread(") == lane.count("asyncio.to_thread(") == 1
