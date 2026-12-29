# SPDX-License-Identifier: Apache-2.0

"""#4191: the CTEM background passes and the scheduled organization syncs run in the worker process.

* the worker starts the background work at startup and stops it (heartbeat cleared) at shutdown;
* a web process skips a CTEM cycle and the scheduler tick's sync step while a worker holds the work;
* without a live worker, with Redis unreadable or with the switch off, the web process runs them;
* the worker's loop runs its cycle whatever the heartbeat says.
"""

from __future__ import annotations

import asyncio
import inspect
from typing import Any

import pytest

from app.services import background_role
from app.services.ctem.scheduling import background_passes as passes


class _Redis:
    def __init__(self, *, broken: bool = False) -> None:
        self.keys: dict[str, str] = {}
        self.ttl: dict[str, int] = {}
        self.broken = broken

    async def set(self, key: str, value: str, *, ex: int) -> bool:
        if self.broken:
            raise ConnectionError("redis down")
        self.keys[key] = value
        self.ttl[key] = ex
        return True

    async def exists(self, key: str) -> int:
        if self.broken:
            raise ConnectionError("redis down")
        return 1 if key in self.keys else 0

    async def delete(self, key: str) -> int:
        if self.broken:
            raise ConnectionError("redis down")
        return 1 if self.keys.pop(key, None) is not None else 0


@pytest.fixture
def redis(monkeypatch: Any) -> _Redis:
    from app.core import redis as redis_module

    fake = _Redis()

    async def client() -> _Redis:
        return fake

    monkeypatch.setattr(redis_module, "redis_client", client)
    return fake


async def test_the_web_process_runs_the_work_while_no_worker_holds_it(redis: _Redis) -> None:
    assert await background_role.web_runs_background_work() is True


async def test_the_web_process_leaves_the_work_to_a_live_worker(redis: _Redis) -> None:
    await background_role.say_worker_holds_it()
    assert redis.ttl[background_role.HEARTBEAT_KEY] == background_role.HEARTBEAT_TTL_SECONDS
    assert await background_role.web_runs_background_work() is False
    await background_role.stop_holding_it()
    assert await background_role.web_runs_background_work() is True


def test_a_web_process_takes_the_work_over_only_after_minutes_of_worker_silence() -> None:
    """#4671: a worker whose loop a pass held 30 s handed its passes to the web pods, which then stalled."""
    assert background_role.HEARTBEAT_TTL_SECONDS >= 120
    assert background_role.HEARTBEAT_TTL_SECONDS >= 10 * background_role.HEARTBEAT_EVERY_SECONDS


async def test_an_unreadable_redis_keeps_the_work_in_the_web_process(monkeypatch: Any) -> None:
    from app.core import redis as redis_module

    fake = _Redis(broken=True)

    async def client() -> _Redis:
        return fake

    monkeypatch.setattr(redis_module, "redis_client", client)
    await background_role.say_worker_holds_it()  # never raises
    assert await background_role.web_runs_background_work() is True


async def test_the_switch_off_keeps_the_work_in_the_web_process(redis: _Redis, monkeypatch: Any) -> None:
    from app.core.config import settings

    await background_role.say_worker_holds_it()
    monkeypatch.setattr(settings, "background_work_in_worker", False)
    assert await background_role.web_runs_background_work() is True


async def _one_loop_turn(monkeypatch: Any, role: str) -> list[bool]:
    ran: list[bool] = []

    async def run_cycle() -> bool:
        ran.append(True)
        return True

    async def stop(_seconds: float) -> None:
        raise asyncio.CancelledError

    monkeypatch.setattr(passes, "run_cycle", run_cycle)
    monkeypatch.setattr(passes.asyncio, "sleep", stop)
    with pytest.raises(asyncio.CancelledError):
        await passes.run_loop(role=role)
    return ran


async def test_a_web_cycle_is_skipped_while_a_worker_holds_the_work(redis: _Redis, monkeypatch: Any) -> None:
    await background_role.say_worker_holds_it()
    assert await _one_loop_turn(monkeypatch, "web") == []


async def test_a_web_cycle_runs_without_a_worker(redis: _Redis, monkeypatch: Any) -> None:
    assert await _one_loop_turn(monkeypatch, "web") == [True]


async def test_the_worker_cycle_runs_whatever_the_heartbeat(redis: _Redis, monkeypatch: Any) -> None:
    await background_role.say_worker_holds_it()
    assert await _one_loop_turn(monkeypatch, "worker") == [True]


async def test_the_worker_loops_say_they_hold_the_work_and_hand_it_back(redis: _Redis, monkeypatch: Any) -> None:
    started = asyncio.Event()

    async def ctem_loop(role: str = "web") -> None:
        assert role == "worker"
        started.set()
        await asyncio.Event().wait()

    async def no_syncs() -> int:
        return 0

    async def no_drain_loop() -> None:
        await asyncio.Event().wait()

    monkeypatch.setattr(passes, "run_loop", ctem_loop)
    monkeypatch.setattr(passes, "run_signal_inbox_loop", no_drain_loop)
    monkeypatch.setattr(background_role, "run_due_syncs_once", no_syncs)
    monkeypatch.setattr(background_role, "_upgrade_repairs_once", no_syncs)
    task = asyncio.create_task(background_role.run_worker_loops())
    await asyncio.wait_for(started.wait(), timeout=1.0)
    assert background_role.HEARTBEAT_KEY in redis.keys
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert background_role.HEARTBEAT_KEY not in redis.keys


def test_the_worker_starts_and_stops_the_background_work() -> None:
    from app import worker

    startup = inspect.getsource(worker.startup)
    shutdown = inspect.getsource(worker.shutdown)
    assert "run_worker_loops()" in startup
    assert "_background_work_task.cancel()" in shutdown


def test_the_tick_runs_the_syncs_only_without_a_worker() -> None:
    from app.services import autonomous

    source = inspect.getsource(autonomous._run_autonomous_tick_inner)
    assert "run_due_syncs(db) if await web_runs_background_work() else 0" in source
