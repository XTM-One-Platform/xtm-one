# SPDX-License-Identifier: Apache-2.0

"""#4524 slice 3: on a new-signal backlog the loop no longer adds a whole cadence of sleep after a long cycle,
and a pass cancelled before its hard limit (a shutdown) is no longer recorded "cancelled past its budget".

Live on ctem.one after slice 1: a 60 s drain made the cycle ~90 s, then ``run_loop`` slept ``LOOP_SECONDS``
more, so the drain passes were ~150 s apart (~2,400 decided an hour against a 4,500 target).
"""

from __future__ import annotations

import asyncio
import time
from typing import Any

import pytest

from app.services.ctem.core import pass_records
from app.services.ctem.scheduling import background_passes as passes
from app.services.ctem.scheduling import pass_runs as ctem_pass_runs
from app.services.ctem.scoping import scope_gate_store as store


@pytest.fixture
def backlog(monkeypatch: Any) -> None:
    monkeypatch.setattr(store, "_new_backlog", store.RECHECK_NEW_BACKLOG_ROWS + 1)


def test_without_a_backlog_the_loop_sleeps_its_whole_cadence(monkeypatch: Any) -> None:
    monkeypatch.setattr(store, "_new_backlog", 10)
    assert passes.loop_sleep(90.0, ran=True) == passes.LOOP_SECONDS
    monkeypatch.setattr(store, "_new_backlog", None)
    assert passes.loop_sleep(90.0, ran=True) == passes.LOOP_SECONDS


@pytest.mark.usefixtures("backlog")
def test_on_a_backlog_the_loop_sleeps_what_is_left_of_its_cadence() -> None:
    assert passes.loop_sleep(20.0, ran=True) == pytest.approx(passes.LOOP_SECONDS - 20.0)
    # A cycle longer than the cadence is followed by the floor alone, never a whole cadence.
    assert passes.loop_sleep(90.0, ran=True) == passes.BACKLOG_LOOP_MIN_SECONDS
    assert passes.loop_sleep(passes.LOOP_SECONDS - 1.0, ran=True) == passes.BACKLOG_LOOP_MIN_SECONDS


@pytest.mark.usefixtures("backlog")
def test_a_cycle_this_process_did_not_run_keeps_the_whole_cadence() -> None:
    # Another replica holds the lock (or the web process leaves it to the worker): no tight polling.
    assert passes.loop_sleep(0.1, ran=False) == passes.LOOP_SECONDS


@pytest.mark.usefixtures("backlog")
async def test_run_loop_sleeps_the_remainder_after_a_long_cycle(monkeypatch: Any) -> None:
    slept: list[float] = []
    ticks = [1000.0, 1090.0]

    class _Clock:
        @staticmethod
        def monotonic() -> float:
            return ticks.pop(0) if len(ticks) > 1 else ticks[0]

    async def run_cycle() -> bool:
        return True

    async def stop(seconds: float) -> None:
        slept.append(seconds)
        raise asyncio.CancelledError

    monkeypatch.setattr(passes, "run_cycle", run_cycle)
    monkeypatch.setattr(passes, "time", _Clock)
    monkeypatch.setattr(passes.asyncio, "sleep", stop)
    with pytest.raises(asyncio.CancelledError):
        await passes.run_loop(role="worker")
    assert slept == [passes.BACKLOG_LOOP_MIN_SECONDS]


def test_a_cancellation_at_the_hard_limit_is_the_budgets() -> None:
    with ctem_pass_runs.hard_limit(time.monotonic()):
        assert ctem_pass_runs.cancel_error() == ctem_pass_runs.CANCELLED_PAST_BUDGET


def test_a_cancellation_before_the_hard_limit_is_not_the_budgets() -> None:
    with ctem_pass_runs.hard_limit(time.monotonic() + 25.0):
        assert ctem_pass_runs.cancel_error() == ctem_pass_runs.CANCELLED_EARLY
    # Outside the background loop no limit is known: not the budget's either.
    assert ctem_pass_runs.cancel_error() == ctem_pass_runs.CANCELLED_EARLY


async def test_track_records_a_shutdown_cancel_as_early(monkeypatch: Any) -> None:
    ends: list[dict[str, Any]] = []

    async def _noop(*_a: Any, **_k: Any) -> None:
        return None

    async def _read(_name: str) -> None:
        return None

    async def _write(_name: str, record: dict[str, Any]) -> None:
        if record.get("state") != pass_records.RUNNING:
            ends.append(dict(record))

    monkeypatch.setattr(pass_records, "read", _read)
    monkeypatch.setattr(ctem_pass_runs, "_write", _write)
    monkeypatch.setattr(ctem_pass_runs, "_beat", _noop)
    monkeypatch.setattr(ctem_pass_runs, "_heartbeat", _noop)
    monkeypatch.setattr(ctem_pass_runs, "_append_history", _noop)
    monkeypatch.setattr(ctem_pass_runs, "_stop_beat", _noop)

    async def _work() -> dict[str, int]:
        raise asyncio.CancelledError

    with ctem_pass_runs.hard_limit(time.monotonic() + 60.0), pytest.raises(asyncio.CancelledError):
        await ctem_pass_runs.track("new_signal_recheck", {}, _work())
    assert ends and ends[-1]["error"] == ctem_pass_runs.CANCELLED_EARLY
