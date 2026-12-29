# SPDX-License-Identifier: Apache-2.0

"""A signal inbox pass says who spent its CPU: the loop thread, each work of the CPU lane, the rest (#4671).

On ctem.one after #5003 (build 6bdcfef, 11 Dec 2026) ``gate resolve`` did not move while the worker
spent 13 to 14.5 s of process CPU a 16 s pass on its 1-CPU limit: the record steps are wall time
summed over 4 workers, so on a saturated worker every step inflates with whatever else runs. The
pass now splits the process CPU by thread, the CPU-lane threads counting their own CPU per work.
"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from functools import partial
from typing import Any

import pytest

from app.services.ctem.cases import inbox_drain
from app.services.ctem.core import cpu_lanes
from app.services.ctem.core.cpu_lanes import LANE_CPU_PREFIX, PASS_PHASES
from app.services.ctem.scoping import gate_reads
from app.services.ctem.signals import signal_inbox as inbox


def _spin(seconds: float) -> str:
    end = time.thread_time() + seconds
    while time.thread_time() < end:  # pure-Python CPU, as the gate's matching
        pass
    return "done"


def resolve(seconds: float) -> str:
    return _spin(seconds)


def test_the_split_names_the_loop_each_lane_work_largest_first_and_the_rest() -> None:
    phases = inbox._phases()
    phases[LANE_CPU_PREFIX + "decide"] = 1.0
    phases[LANE_CPU_PREFIX + "resolve"] = 6.0
    assert inbox.cpu_split(14.0, 4.5, phases) == "loop 4.5s, lane resolve 6.0s, lane decide 1.0s, other 2.5s"


def test_the_rest_is_never_negative() -> None:
    assert inbox.cpu_split(1.0, 2.0, {}) == "loop 2.0s, other 0.0s"


def test_the_phase_line_carries_the_split_after_the_process_cpu() -> None:
    phases = inbox._phases()
    phases["record"] = 6.0
    phases[LANE_CPU_PREFIX + "resolve"] = 3.0
    line = inbox.phase_line(phases, {"recorded": 4}, workers=4, wall=16.0, cpu=13.9, loop_cpu=5.0)
    assert line.endswith("; process CPU 13.9s (loop 5.0s, lane resolve 3.0s, other 5.9s)")
    # The lane CPU is no record step: the wall steps stay what they were.
    assert "record steps" not in line


def test_a_lane_cpu_outside_a_pass_is_dropped() -> None:
    cpu_lanes.add_lane_cpu("resolve", 1.0)
    assert PASS_PHASES.get() is None


async def test_the_lane_charges_the_cpu_its_threads_spent_per_work() -> None:
    phases = inbox._phases()
    token = PASS_PHASES.set(phases)
    try:
        answers = await asyncio.gather(*(cpu_lanes.run_in_cpu_lane(partial(resolve, 0.02)) for _ in range(4)))
    finally:
        PASS_PHASES.reset(token)
    assert answers == ["done"] * 4
    # CPU of the threads, never the wall time spent queuing for a place in the lane.
    assert phases[LANE_CPU_PREFIX + "resolve"] == pytest.approx(0.08, abs=0.04)


async def test_a_pass_logs_the_split_of_its_cpu(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    org = uuid.uuid4()

    async def primary() -> Any:
        return org

    async def drain(limit: int, *, deadline: float | None = None) -> dict[str, int]:
        await cpu_lanes.run_in_cpu_lane(partial(resolve, 0.02))
        counts = inbox._counts()
        counts["recorded"] = 1
        counts["deferred"] = 1
        return counts

    monkeypatch.setattr(inbox, "_SHARED_GATE_READS", {("profile", org): (time.monotonic(), "profile")})
    monkeypatch.setattr(gate_reads, "_prepare_task", None)
    monkeypatch.setattr(inbox, "_primary_organization_id", primary)
    monkeypatch.setattr(inbox_drain, "drain", drain)
    monkeypatch.setattr(inbox, "drain_workers", lambda: 1)
    with caplog.at_level(logging.INFO, logger=inbox_drain.__name__):
        await inbox_drain.drain_within(5.0)
    lines = [r.getMessage() for r in caplog.records if "pass phases" in r.getMessage()]
    assert len(lines) == 1
    assert "process CPU" in lines[0] and "(loop " in lines[0] and "lane resolve " in lines[0] and "other " in lines[0]
