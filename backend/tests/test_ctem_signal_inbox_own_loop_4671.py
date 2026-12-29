# SPDX-License-Identifier: Apache-2.0

"""The signal inbox drains on a loop of its own in the worker (#4671 slice 4b).

On ctem.one (10 Dec 2026) the inbox held 95,792 deliveries while the worker drained it once per
CTEM cycle, behind twenty other passes: one pass every ~80 s recorded 35 to 144 deliveries. The
worker now drains it pass after pass on its own task; the cycle's ``signal inbox`` pass stands
aside while that loop runs, and a web process without a worker still drains it in the cycle.
No DB: the drain is a double.
"""

from __future__ import annotations

import asyncio
import inspect
from typing import Any

import pytest

from app.services import background_role
from app.services.ctem.cases import inbox_drain
from app.services.ctem.reporting import signal_inbox_metrics as ctem_signal_inbox_metrics
from app.services.ctem.scheduling import background_passes as passes
from app.services.ctem.scoping import gate_reads
from app.services.ctem.signals import signal_inbox as ctem_signal_inbox


@pytest.fixture
def drains(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """Each call of the inbox drain, its deadline recorded; 200 recorded a pass, as a backlog answers."""
    calls: list[float] = []

    async def drain_within(*, deadline: float) -> dict[str, int]:
        calls.append(deadline)
        return {"recorded": 200, "recorded_noop": 0, "retried": 0, "dead_lettered": 0, "coalesced": 0, "deferred": 0}

    async def nothing(*_args: Any, **_kwargs: Any) -> None:
        return None

    monkeypatch.setattr(inbox_drain, "drain_within", drain_within)
    monkeypatch.setattr(ctem_signal_inbox, "refresh_dead_letter_gauge", nothing)
    monkeypatch.setattr(ctem_signal_inbox_metrics, "refresh_oldest_age", nothing)
    monkeypatch.setattr(ctem_signal_inbox_metrics, "check_baseline", nothing)
    monkeypatch.setattr(ctem_signal_inbox_metrics, "note_settled", lambda _drained: None)

    async def track(_name: str, _settings: Any, work: Any) -> Any:
        return await work

    monkeypatch.setattr("app.services.ctem.scheduling.background_passes.ctem_pass_runs.track", track)
    return calls


def test_a_pass_that_recorded_is_followed_at_once_and_an_idle_one_waits() -> None:
    assert passes.signal_inbox_loop_sleep({"recorded": 108}) == passes.DRAIN_LOOP_BUSY_SECONDS
    assert passes.signal_inbox_loop_sleep({"recorded_noop": 3}) == passes.DRAIN_LOOP_BUSY_SECONDS
    assert passes.signal_inbox_loop_sleep({"coalesced": 2, "dead_lettered": 1}) == passes.DRAIN_LOOP_BUSY_SECONDS
    # A pass cut by its budget under a backlog settled some and deferred the rest: the backlog, at once
    # (ctem.one, build 794c71c: the idle 10 s after every such pass drained one pass every ~26 s).
    assert passes.signal_inbox_loop_sleep({"recorded": 108, "deferred": 48}) == passes.DRAIN_LOOP_BUSY_SECONDS
    # Only retries left, the gate reads still building, or an empty inbox: the idle wait.
    assert passes.signal_inbox_loop_sleep({"deferred": 48}) == passes.DRAIN_LOOP_IDLE_SECONDS
    assert passes.signal_inbox_loop_sleep({"retried": 5}) == passes.DRAIN_LOOP_IDLE_SECONDS
    assert passes.signal_inbox_loop_sleep({}) == passes.DRAIN_LOOP_IDLE_SECONDS
    assert passes.DRAIN_LOOP_BUSY_SECONDS < passes.LOOP_SECONDS
    assert passes.DRAIN_LOOP_IDLE_SECONDS < passes.LOOP_SECONDS


async def test_the_own_loop_drains_pass_after_pass_on_a_backlog(
    drains: list[float], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A backlog of 95,792 at 200 a pass: the loop starts the next pass after a busy sleep, never a cycle."""
    slept: list[float] = []

    async def sleep(seconds: float) -> None:
        slept.append(seconds)
        if len(slept) >= 5:
            raise asyncio.CancelledError

    monkeypatch.setattr("app.services.ctem.scheduling.background_passes.asyncio.sleep", sleep)
    with pytest.raises(asyncio.CancelledError):
        await passes.run_signal_inbox_loop()
    assert len(drains) == 5
    assert slept == [passes.DRAIN_LOOP_BUSY_SECONDS] * 5
    # Budgeted as the cycle's pass was: every drain is given a deadline of PASS_BUDGET_SECONDS.
    assert passes._drain_loop_running is False


async def test_the_cycle_pass_stands_aside_while_the_own_loop_runs(
    drains: list[float], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(passes, "_drain_loop_running", True)
    await passes._signal_inbox(0.0)
    assert drains == []
    monkeypatch.setattr(passes, "_drain_loop_running", False)
    await passes._signal_inbox(0.0)
    assert len(drains) == 1


async def test_the_loop_flag_is_set_while_it_runs_and_cleared_at_its_stop(
    drains: list[float], monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[bool] = []

    async def sleep(_seconds: float) -> None:
        seen.append(passes._drain_loop_running)
        raise asyncio.CancelledError

    monkeypatch.setattr("app.services.ctem.scheduling.background_passes.asyncio.sleep", sleep)
    with pytest.raises(asyncio.CancelledError):
        await passes.run_signal_inbox_loop()
    assert seen == [True]
    assert passes._drain_loop_running is False


async def test_a_drain_that_raises_never_stops_the_loop(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[int] = []

    async def failing(_deadline: float) -> dict[str, int]:
        calls.append(1)
        raise RuntimeError("database gone")

    slept: list[float] = []

    async def sleep(seconds: float) -> None:
        slept.append(seconds)
        if len(slept) >= 2:
            raise asyncio.CancelledError

    monkeypatch.setattr(passes, "_drain_inbox", failing)
    monkeypatch.setattr("app.services.ctem.scheduling.background_passes.asyncio.sleep", sleep)
    with pytest.raises(asyncio.CancelledError):
        await passes.run_signal_inbox_loop()
    assert len(calls) == 2
    assert slept == [passes.DRAIN_LOOP_IDLE_SECONDS] * 2


async def test_two_waiters_on_one_gate_reads_build_never_read_a_cleared_handle(monkeypatch: pytest.MonkeyPatch) -> None:
    """ctem.one (build 794c71c, worker boot): the lookup retry failed with ``'NoneType' object has no attribute
    'done'`` in ``_gate_reads_ready``: a second caller saw the build done and cleared the module's handle while
    the first was still awaiting it. Each caller now holds the build it waits on."""
    import uuid

    from app.services.ctem.scoping import read_cache

    organization_id = uuid.uuid4()
    gate = asyncio.Event()

    async def primary() -> Any:
        return organization_id

    async def prepare(org: Any) -> None:
        await gate.wait()
        import time as _time

        ctem_signal_inbox._SHARED_GATE_READS[("profile", org)] = (_time.monotonic(), object())

    monkeypatch.setattr(ctem_signal_inbox, "_primary_organization_id", primary)
    monkeypatch.setattr(gate_reads, "_prepare", prepare)
    monkeypatch.setattr(gate_reads, "_prepare_task", None)
    monkeypatch.setattr(ctem_signal_inbox, "_SHARED_GATE_READS", {})
    assert read_cache.READ_CACHE_SECONDS > ctem_signal_inbox.PREPARE_MARGIN_SECONDS

    import time

    deadline = time.monotonic() + 5.0
    first = asyncio.ensure_future(gate_reads.cached_reads_ready(deadline))
    second = asyncio.ensure_future(gate_reads.cached_reads_ready(deadline))
    await asyncio.sleep(0)
    gate.set()
    assert await asyncio.gather(first, second) == [True, True]
    assert gate_reads._prepare_task is None


def test_the_worker_starts_the_own_drain_loop() -> None:
    source = inspect.getsource(background_role.run_worker_loops)
    assert "run_signal_inbox_loop()" in source
    assert 'name="ctem-signal-inbox-drain"' in source
    # The web process keeps the cycle's pass, never the own loop: only the worker starts it.
    from app import main

    assert "run_signal_inbox_loop" not in inspect.getsource(main)
