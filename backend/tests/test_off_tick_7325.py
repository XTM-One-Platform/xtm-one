# SPDX-License-Identifier: Apache-2.0

"""#7325: a step of the scheduler tick that waits on an outside system runs beside the tick."""

from __future__ import annotations

import asyncio
import inspect
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import timedelta
from typing import Any

import pytest

from app.services import autonomous, off_tick, wall_clock_schedule


@asynccontextmanager
async def _session() -> AsyncIterator[object]:
    yield object()


@pytest.fixture
def completed(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The steps whose pass ended; every step is due."""
    ended: list[str] = []

    async def claim(job: wall_clock_schedule.Job, **_kw: Any) -> object:
        return job

    async def complete(job: Any, **_kw: Any) -> None:
        ended.append(job.name)

    monkeypatch.setattr("app.core.database.async_session", _session)
    monkeypatch.setattr(wall_clock_schedule, "claim", claim)
    monkeypatch.setattr(wall_clock_schedule, "complete", complete)
    monkeypatch.setattr(off_tick, "_RUNNING", {})
    return ended


def _job(name: str) -> wall_clock_schedule.Job:
    return wall_clock_schedule.Job(name, timedelta(0), timedelta(minutes=1))


async def _all_ended() -> None:
    await asyncio.gather(*off_tick._RUNNING.values())


async def test_the_tick_goes_on_while_a_step_waits_and_never_starts_it_twice(completed: list[str]) -> None:
    release, ran = asyncio.Event(), 0

    async def slow(_db: object) -> int:
        nonlocal ran
        ran += 1
        await release.wait()
        return 1

    assert off_tick.start(_job("slow"), slow) is True
    await asyncio.sleep(0.01)
    assert off_tick.start(_job("slow"), slow) is False
    assert (ran, completed) == (1, [])
    release.set()
    await _all_ended()
    assert completed == ["slow"]
    assert off_tick.start(_job("slow"), slow) is True
    await _all_ended()
    assert ran == 2


async def test_a_process_runs_two_steps_at_most_at_once(completed: list[str]) -> None:
    running = most = 0

    async def step(_db: object) -> None:
        nonlocal running, most
        running += 1
        most = max(most, running)
        await asyncio.sleep(0.01)
        running -= 1

    for n in range(6):
        off_tick.start(_job(f"step-{n}"), step)
    await _all_ended()
    assert most == off_tick.AT_ONCE == 2
    assert len(completed) == 6


async def test_a_step_that_fails_is_ended_and_runs_again(completed: list[str]) -> None:
    async def broken(_db: object) -> None:
        raise RuntimeError("the repository did not answer")

    off_tick.start(_job("broken"), broken)
    await _all_ended()
    assert completed == ["broken"]
    assert off_tick.start(_job("broken"), broken) is True
    await _all_ended()


async def test_a_step_that_is_not_due_does_nothing(completed: list[str], monkeypatch: pytest.MonkeyPatch) -> None:
    async def not_due(_job: object, **_kw: Any) -> None:
        return None

    async def step(_db: object) -> None:
        raise AssertionError("not due")

    monkeypatch.setattr(wall_clock_schedule, "claim", not_due)
    off_tick.start(_job("held"), step)
    await _all_ended()
    assert completed == []


def test_the_tick_awaits_no_step_that_reads_an_outside_system() -> None:
    source = inspect.getsource(autonomous._run_autonomous_tick_inner)
    for step in (
        "process_scheduled_nova_syncs",
        "process_scheduled_syncs",
        "_refresh_stale_skills",
        "refresh_if_due",
        "refresh_due",
        "component_versions_tick",
        "analysis_tick",
    ):
        assert step in source, step
        assert f"await {step}(" not in source, step
