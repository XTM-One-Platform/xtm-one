"""The ``ctem_pass_cancelled`` count is a rolling one-hour count (#4076).

- Each cancellation is one member of a per-pass sorted set scored by its time; a read trims what is older
  than :data:`CANCELLED_WINDOW_SECONDS` and counts the rest, so the count shrinks as cancellations age out.
- A streak with no one-hour gap reports the cancellations of the last hour, never the streak's total.
- The finding names the last cancellation's time (``last at HH:MMZ``) and is gone once the hour is empty.
- A key of another type (the #4049 hash) never raises: that pass is left out.

dev-docs/ctem-cases.md section 9bis.3 is the contract.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest

from app.services import fleet_health_signals as signals
from app.services.ctem.scheduling import background_passes as passes

MINUTE = 60.0
T0 = datetime(2026, 12, 6, 12, 0, tzinfo=UTC).timestamp()


class WrongTypeError(Exception):
    """What Redis answers a sorted-set command on a key of another type."""


class FakeRedis:
    def __init__(self) -> None:
        self.zsets: dict[str, dict[str, float]] = {}
        self.hashes: dict[str, dict[str, str]] = {}
        self.expiries: dict[str, int] = {}

    def _zset(self, key: str) -> dict[str, float]:
        if key in self.hashes:
            raise WrongTypeError("WRONGTYPE Operation against a key holding the wrong kind of value")
        return self.zsets.setdefault(key, {})

    async def zadd(self, key: str, mapping: dict[str, float]) -> int:
        self._zset(key).update(mapping)
        return len(mapping)

    async def zremrangebyscore(self, key: str, low: Any, high: float) -> int:
        row = self._zset(key)
        gone = [member for member, score in row.items() if score <= high]
        for member in gone:
            del row[member]
        return len(gone)

    async def zcard(self, key: str) -> int:
        return len(self._zset(key))

    async def zrange(self, key: str, start: int, end: int, withscores: bool = False) -> list[Any]:
        ranked = sorted(self._zset(key).items(), key=lambda item: item[1])
        stop = None if end == -1 else end + 1
        return ranked[start:stop]

    async def expire(self, key: str, seconds: int) -> bool:
        self.expiries[key] = seconds
        return True


class Clock:
    def __init__(self) -> None:
        self.now = T0

    def at(self, minutes: float) -> None:
        self.now = T0 + minutes * MINUTE


@pytest.fixture
def redis(monkeypatch: pytest.MonkeyPatch) -> FakeRedis:
    from app.core import redis as redis_module

    client = FakeRedis()

    async def _client() -> FakeRedis:
        return client

    monkeypatch.setattr(redis_module, "redis_client", _client)
    return client


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Clock:
    fake = Clock()
    monkeypatch.setattr(passes, "_now", lambda: fake.now)
    return fake


async def _cancel_at(clock: Clock, minutes: float, name: str = "case sweep") -> None:
    clock.at(minutes)
    await passes._record_cancel(name)


async def _count_at(clock: Clock, minutes: float, name: str = "case sweep") -> int:
    clock.at(minutes)
    return (await passes.cancelled_passes((name,))).get(name, {}).get("count", 0)


async def test_three_cancellations_age_out_one_by_one(redis: FakeRedis, clock: Clock) -> None:
    for minutes in (0, 10, 50):
        await _cancel_at(clock, minutes)
    assert await _count_at(clock, 55) == 3
    assert await _count_at(clock, 65) == 2
    assert await _count_at(clock, 105) == 1
    clock.at(110)
    assert await passes.cancelled_passes(("case sweep",)) == {}
    assert await signals._cancelled_pass_findings() == []


async def test_a_three_hour_streak_reports_the_last_hour_only(redis: FakeRedis, clock: Clock) -> None:
    for minutes in range(0, 180, 10):
        await _cancel_at(clock, minutes)
    assert await _count_at(clock, 175) == 6
    assert len(redis.zsets[f"{passes.CANCELLED_KEY_PREFIX}case sweep"]) <= 7


async def test_the_record_expires_one_window_after_its_last_cancellation(redis: FakeRedis, clock: Clock) -> None:
    await _cancel_at(clock, 0)
    assert redis.expiries[f"{passes.CANCELLED_KEY_PREFIX}case sweep"] == passes.CANCELLED_WINDOW_SECONDS


async def test_the_finding_names_the_last_cancellation_time(redis: FakeRedis, clock: Clock) -> None:
    await _cancel_at(clock, 0)
    await _cancel_at(clock, 50)
    clock.at(55)
    [finding] = await signals._cancelled_pass_findings()
    assert finding.kind == "ctem_pass_cancelled"
    assert finding.evidence == ["case_sweep:2"]
    assert "in the last hour" in finding.summary
    assert "'case sweep' x2, last at 12:50Z (" in finding.summary
    assert (await passes.cancelled_passes(("case sweep",)))["case sweep"] == {
        "count": 2,
        "last_at": str(int(T0 + 50 * MINUTE)),
        "slot": "released",
    }


async def test_a_key_of_another_type_is_left_out_never_raised(redis: FakeRedis, clock: Clock) -> None:
    redis.hashes[f"{passes.CANCELLED_KEY_PREFIX}cases recompute"] = {"count": "4"}
    await _cancel_at(clock, 0, "cases recompute")
    await _cancel_at(clock, 0, "case sweep")
    assert await passes.cancelled_passes(("cases recompute", "case sweep")) == {
        "case sweep": {"count": 1, "last_at": str(int(T0)), "slot": "released"}
    }


def test_the_rolling_record_has_its_own_prefix() -> None:
    assert passes.CANCELLED_KEY_PREFIX == "ctem:pass-cancelled-at:"
    assert passes.CANCELLED_WINDOW_SECONDS == 3600
