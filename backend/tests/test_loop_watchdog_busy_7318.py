# SPDX-License-Identifier: Apache-2.0

"""#7318: the watchdog names what kept the process busy from the CPU each thread used, in one line per episode."""

from __future__ import annotations

import asyncio
import logging
import sys
import threading
import time

import pytest

from app.core import loop_watchdog
from app.core.loop_watchdog import BusyEpisodes, EventLoopWatchdog


def _run(episodes: BusyEpisodes, shares: list[float], *, start: float = 0.0) -> list[loop_watchdog._BusyEpisode]:
    """One sample a second, the process using *shares* of a core; the episodes answered."""
    cpu, ended = 0.0, []
    for second, share in enumerate([0.0, *shares]):
        cpu += share
        episode = episodes.sample(start + second, cpu, None, None)
        if episode is not None:
            ended.append(episode)
    return ended


@pytest.fixture
def threads(monkeypatch: pytest.MonkeyPatch) -> dict[int, float]:
    held: dict[int, float] = {}
    monkeypatch.setattr(loop_watchdog, "_thread_cpu_seconds", lambda: dict(held))
    return held


def test_a_long_busy_stretch_is_one_episode(threads: dict[int, float]) -> None:
    # Two short pauses inside it do not cut it in two.
    ended = _run(BusyEpisodes(), [1.0] * 30 + [0.1] * 3 + [1.0] * 30 + [0.1] * 3 + [1.0] * 20 + [0.1] * 30)
    assert len(ended) == 1
    assert ended[0].last_busy - ended[0].started == 86


def test_short_and_scattered_work_is_no_episode(threads: dict[int, float]) -> None:
    assert _run(BusyEpisodes(), [1.0] * 20 + [0.1] * 30) == []
    # A burst every five seconds: the core was mostly free.
    assert _run(BusyEpisodes(), ([1.0] + [0.1] * 4) * 30 + [0.0] * 30) == []


def test_the_threads_are_read_only_while_the_process_is_busy(monkeypatch: pytest.MonkeyPatch) -> None:
    reads: list[int] = []

    def _read() -> dict[int, float]:
        reads.append(1)
        return {}

    monkeypatch.setattr(loop_watchdog, "_thread_cpu_seconds", _read)
    _run(BusyEpisodes(), [0.2] * 50)
    assert reads == []


def _spin_for_7318(stop: threading.Event) -> None:
    while not stop.is_set():
        sum(range(1000))


@pytest.mark.skipif(sys.platform != "linux", reason="the CPU of a thread is read from /proc")
async def test_the_line_names_the_busy_thread_not_the_loop(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(loop_watchdog, "BUSY_EPISODE_SECONDS", 0.5)
    monkeypatch.setattr(loop_watchdog, "BUSY_EPISODE_GAP_SECONDS", 0.3)
    # On a busy test machine this process gets a part of a core only.
    monkeypatch.setattr(loop_watchdog, "BUSY_CORE_SHARE", 0.1)
    monkeypatch.setattr(loop_watchdog, "_APP_DIR", __file__)
    watchdog = EventLoopWatchdog(threshold_seconds=60, interval_seconds=0.05, name="busy-7318")
    stop = threading.Event()

    def _lines() -> list[str]:
        return [m for m in (r.getMessage() for r in caplog.records) if "'busy-7318' was busy for" in m]

    with caplog.at_level(logging.WARNING, logger="app.loop_watchdog"):
        watchdog.start()
        spinning = asyncio.create_task(asyncio.to_thread(_spin_for_7318, stop))
        try:
            await asyncio.sleep(1.5)
            stop.set()
            await spinning
            deadline = time.monotonic() + 20
            while not _lines() and time.monotonic() < deadline:
                await asyncio.sleep(0.05)
        finally:
            stop.set()
            watchdog.stop()
    (line,) = _lines()
    assert line.split("Most CPU: ")[1].split("; ")[0].endswith("s _spin_for_7318"), line


async def test_the_loop_is_named_by_the_task_it_runs() -> None:
    loop = asyncio.get_running_loop()
    named: list[str] = []

    async def _nightly_read() -> None:
        # Read from another thread, as the sampler does, while the loop is inside this task.
        reader = threading.Thread(target=lambda: named.append(loop_watchdog._task_name(loop)))
        reader.start()
        reader.join()

    await asyncio.create_task(_nightly_read(), name="ctem-cases-refresh")
    await asyncio.create_task(_nightly_read())
    assert named[0] == "task ctem-cases-refresh"
    assert named[1].endswith("_nightly_read")
