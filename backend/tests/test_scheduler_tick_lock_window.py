"""The scheduler ticks once per minute for the whole platform (#7089).

The real ``main._autonomous_loop`` runs here, one per simulated worker, on an
event loop whose clock jumps to the next timer: a day of ticks takes seconds.
Each worker has its own wall clock, which may differ from the clock of Redis.

* every minute gets one tick, whatever the length of the ticks;
* a worker held for ten minutes costs no window while the others run;
* pods whose clocks differ by a few seconds neither repeat nor lose a minute;
* during a rolling deployment, workers of an older build add no second tick;
* a tick that raises is not run again in its window, and its loop goes on;
* a worker ticks at startup when its window is still free;
* the build refresh of every worker is spread over the minute.
"""

from __future__ import annotations

import asyncio
import contextvars
import itertools
import random
from collections import Counter
from collections.abc import Awaitable, Callable
from typing import Any

import pytest

from app import main
from app.services import scheduler_window

_EPOCH = 1_798_459_200.0  # 2026-12-28T12:00:00Z, a minute boundary
_MINUTE = 60.0
_OPENS = scheduler_window.WINDOW_OPENS_AT_SECOND

_worker: contextvars.ContextVar[str] = contextvars.ContextVar("worker", default="")
_skew: contextvars.ContextVar[float] = contextvars.ContextVar("skew", default=0.0)


class _JumpingLoop(asyncio.SelectorEventLoop):
    """An event loop that never waits: its clock jumps to the next timer."""

    _selector: Any

    def __init__(self) -> None:
        self._jumped = 0.0
        super().__init__()
        select = self._selector.select

        def _select(timeout: float | None = None) -> Any:
            if timeout:
                self._jumped += timeout
            return select(0)

        self._selector.select = _select

    def time(self) -> float:
        return self._jumped


class _FakeRedis:
    """The commands of the scheduler, with keys that expire on the simulated clock."""

    def __init__(self) -> None:
        self.store: dict[str, tuple[str, float]] = {}
        self.down = False

    def _now(self) -> float:
        if self.down:
            raise ConnectionError("redis is down")
        return _EPOCH + asyncio.get_running_loop().time()

    def _live(self, key: str) -> tuple[str, float] | None:
        entry = self.store.get(key)
        return entry if entry is not None and entry[1] > self._now() else None

    async def time(self) -> tuple[int, int]:
        now = self._now()
        return int(now), int(now % 1 * 1_000_000)

    async def set(self, key: str, value: str, *, nx: bool = False, ex: int) -> bool | None:
        now = self._now()
        if nx and self._live(key) is not None:
            return None
        self.store[key] = (value, now + ex)
        return True

    async def get(self, key: str) -> str | None:
        entry = self._live(key)
        return None if entry is None else entry[0]

    async def pttl(self, key: str) -> int:
        entry = self._live(key)
        return -2 if entry is None else int((entry[1] - self._now()) * 1000)


class _Platform:
    """The workers of a platform sharing one Redis, and what they did when."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, tick_length: Callable[[str], float]) -> None:
        self.redis = _FakeRedis()
        self.ticks: list[tuple[str, float, float]] = []  # worker, time of Redis, clock of its pod
        self.refreshes: list[tuple[str, float]] = []
        self.tick_error: Exception | None = None
        self._tick_length = tick_length

        async def _client() -> _FakeRedis:
            return self.redis

        async def _refresh() -> bool:
            self.refreshes.append((_worker.get(), self._now()))
            return True

        monkeypatch.setattr("app.core.redis.redis_client", _client)
        monkeypatch.setattr("app.services.autonomous.run_autonomous_tick", self._tick)
        monkeypatch.setattr("app.services.platform_builds.refresh_running_build_if_due", _refresh)
        monkeypatch.setattr(scheduler_window, "_wall_clock", lambda: self._now() + _skew.get())

    @staticmethod
    def _now() -> float:
        return _EPOCH + asyncio.get_running_loop().time()

    async def _tick(self) -> int:
        self.ticks.append((_worker.get(), self._now(), self._now() + _skew.get()))
        if self.tick_error is not None:
            raise self.tick_error
        await asyncio.sleep(self._tick_length(_worker.get()))
        return 0

    async def _older_build_loop(self) -> None:
        """The loop of the builds before #7089: a 55 s key, then a fixed sleep."""
        while True:
            if await self.redis.set("copilot:scheduler_tick_lock", "1", nx=True, ex=55):
                await self._tick()
            await asyncio.sleep(60)

    def run(self, seconds: float, workers: list[dict[str, Any]]) -> None:
        async def _worker_main(index: int, spec: dict[str, Any]) -> None:
            _worker.set(spec.get("name", f"w{index}"))
            _skew.set(spec.get("skew", 0.0))
            await asyncio.sleep(spec.get("starts", index * 0.7))
            loop: Callable[[], Awaitable[None]] = self._older_build_loop if spec.get("older") else main._autonomous_loop
            if "stops" not in spec:
                await loop()
            try:
                await asyncio.wait_for(loop(), spec["stops"])
            except TimeoutError:
                return

        async def _main() -> None:
            tasks = [asyncio.create_task(_worker_main(i, spec)) for i, spec in enumerate(workers)]
            await asyncio.sleep(seconds)
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

        loop = _JumpingLoop()
        try:
            loop.run_until_complete(_main())
        finally:
            loop.close()

    def per_window(self) -> Counter[int]:
        return Counter(int((at - _EPOCH - _OPENS) // _MINUTE) for _, at, _ in self.ticks)

    def cron_slots_seen(self) -> list[int]:
        """The latest ``* * * * *`` slot each tick reads as due on the clock of its pod."""
        return [int((pod_clock - _EPOCH) // _MINUTE) for _, _, pod_clock in self.ticks]


def _usual_ticks() -> Callable[[str], float]:
    lengths = random.Random(7089)  # noqa: S311
    return lambda _worker: lengths.uniform(5, 40)


@pytest.mark.parametrize("workers", [1, 2, 4, 8])
def test_a_day_of_ticks_reaches_every_minute_once(monkeypatch: Any, workers: int) -> None:
    platform = _Platform(monkeypatch, _usual_ticks())
    platform.run(1441 * _MINUTE, [{}] * workers)

    per_window = platform.per_window()
    assert [window for window in range(1440) if per_window[window] != 1] == []
    slots = platform.cron_slots_seen()
    assert set(range(1, 1440)) <= set(slots)


def test_a_worker_held_ten_minutes_costs_no_window(monkeypatch: Any) -> None:
    usual = _usual_ticks()
    held: list[str] = []

    def _length(worker: str) -> float:
        if not held:
            held.append(worker)
            return 600.0
        return usual(worker)

    platform = _Platform(monkeypatch, _length)
    platform.run(60 * _MINUTE, [{}] * 4)

    per_window = platform.per_window()
    assert [window for window in range(59) if per_window[window] != 1] == []
    held_at = platform.ticks[0][1]
    assert not [at for worker, at, _ in platform.ticks[1:] if worker == held[0] and at < held_at + 600]


def test_a_single_worker_past_its_window_serves_the_open_one_at_once(monkeypatch: Any) -> None:
    lengths = iter([70.0])
    platform = _Platform(monkeypatch, lambda _worker: next(lengths, 5.0))
    platform.run(5 * _MINUTE, [{"starts": _OPENS}])

    assert [round(at - _EPOCH) for _, at, _ in platform.ticks][:3] == [5, 75, 125]
    assert max(platform.per_window().values()) == 1


@pytest.mark.parametrize("skews", [(0.0, 3.0), (0.0, -3.0), (-1.5, 1.5)])
def test_pods_three_seconds_apart_neither_repeat_nor_lose_a_minute(
    monkeypatch: Any, skews: tuple[float, float]
) -> None:
    platform = _Platform(monkeypatch, _usual_ticks())
    platform.run(240 * _MINUTE, [{"skew": skew, "starts": 10 + index} for index, skew in enumerate(skews)])

    assert {worker for worker, _, _ in platform.ticks} == {"w0", "w1"}
    assert max(platform.per_window().values()) == 1
    slots = platform.cron_slots_seen()
    assert slots == list(range(slots[0], slots[0] + len(slots)))
    assert len(slots) >= 239


@pytest.mark.parametrize("new_build_starts", [600.0, 604.0, 606.0, 630.0, 659.0])
def test_a_rolling_deployment_runs_one_tick_per_minute(monkeypatch: Any, new_build_starts: float) -> None:
    platform = _Platform(monkeypatch, _usual_ticks())
    older = [{"name": f"old{i}", "older": True, "starts": 7.3 * i, "stops": 3600.0} for i in range(4)]
    newer = [{"name": f"new{i}", "starts": new_build_starts + i} for i in range(4)]
    platform.run(120 * _MINUTE, older + newer)

    first_new = min(at for worker, at, _ in platform.ticks if worker.startswith("new"))
    assert not [at for worker, at, _ in platform.ticks if worker.startswith("old") and at > first_new]
    per_window = platform.per_window()
    first_window = int((new_build_starts - _OPENS) // _MINUTE)
    assert [window for window in range(first_window, 118) if per_window[window] != 1] == []


def test_a_tick_that_raises_is_not_run_again_in_its_window(monkeypatch: Any, caplog: Any) -> None:
    platform = _Platform(monkeypatch, _usual_ticks())
    platform.tick_error = RuntimeError("tick exploded")
    with caplog.at_level("ERROR", logger="app.main"):
        platform.run(10 * _MINUTE, [{"starts": 6.0 + i} for i in range(4)])

    per_window = platform.per_window()
    assert [per_window[window] for window in range(9)] == [1] * 9
    assert sum("Assignment scheduler error" in r.getMessage() for r in caplog.records) == len(platform.ticks)


def test_a_worker_ticks_at_startup_only_when_its_window_is_free(monkeypatch: Any) -> None:
    platform = _Platform(monkeypatch, _usual_ticks())
    platform.run(50.0, [{"starts": 20.0}, {"starts": 25.0}])

    assert [(worker, round(at - _EPOCH)) for worker, at, _ in platform.ticks] == [("w0", 20)]


def test_an_unreachable_redis_is_asked_once_per_window(monkeypatch: Any, caplog: Any) -> None:
    platform = _Platform(monkeypatch, _usual_ticks())
    platform.redis.down = True
    with caplog.at_level("ERROR", logger="app.main"):
        platform.run(10 * _MINUTE, [{"starts": 6.0}])

    assert platform.ticks == []
    assert sum("Assignment scheduler error" in r.getMessage() for r in caplog.records) == 10


def test_every_worker_refreshes_its_build_at_its_own_moment(monkeypatch: Any) -> None:
    """#4253: a worker that never wins a tick refreshes too; #7089: not all at the same second."""
    moments = iter(range(5, 41, 5))
    monkeypatch.setattr(scheduler_window, "own_moment", lambda: float(next(moments)))
    platform = _Platform(monkeypatch, lambda _worker: 1.0)
    platform.run(30 * _MINUTE, [{"starts": 6.0} for _ in range(8)])

    by_worker: dict[str, list[float]] = {}
    for worker, at in platform.refreshes:
        by_worker.setdefault(worker, []).append(at)
    assert len(by_worker) == 8
    for times in by_worker.values():
        assert max(later - earlier for earlier, later in itertools.pairwise(times)) <= 61
    # Past the one each worker does at startup, no two fall in the same second.
    seconds = Counter(int(at) for times in by_worker.values() for at in times[1:])
    assert max(seconds.values()) == 1


def test_the_own_moments_are_spread_inside_the_window() -> None:
    low, high = scheduler_window.OWN_MOMENT_RANGE_SECONDS
    drawn = [scheduler_window.own_moment() for _ in range(200)]
    assert low <= min(drawn) and max(drawn) <= high < scheduler_window.WINDOW_SECONDS
    assert max(drawn) - min(drawn) > 10
