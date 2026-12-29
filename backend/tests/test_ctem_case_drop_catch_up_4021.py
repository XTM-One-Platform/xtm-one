# SPDX-License-Identifier: Apache-2.0

"""A ``ctem_case.opened`` dropped at the queue limit is asked again within minutes, and the drop is seen (#4021).

- A ``drop_newest`` drop of a re-raised case opening arms one debounced short catch-up
  per owner; a second drop within the window arms nothing new.
- The short pass catches up that owner only, through the bounded ``catch_up``, and
  arms again while cases are left for headroom (no ask spent on them).
- The drop is counted per automation for the burst and answered by ``get_fleet_health``
  as ``case_deliveries_dropped``.
"""

from __future__ import annotations

from typing import Any

import pytest

from app.services import fleet_health_signals as signals
from app.services.ctem.cases import case_drop_catch_up as drops
from app.services.ctem.cases import case_routing as routing


class FakeRedis:
    def __init__(self) -> None:
        self.data: dict[str, Any] = {}
        self.zsets: dict[str, dict[str, float]] = {}
        self.hashes: dict[str, dict[str, str]] = {}

    async def set(self, key: str, value: Any, ex: Any = None, nx: bool = False) -> bool:
        if nx and key in self.data:
            return False
        self.data[key] = value
        return True

    async def get(self, key: str) -> Any:
        return self.data.get(key)

    async def delete(self, key: str) -> int:
        return 1 if self.data.pop(key, None) is not None else 0

    async def expire(self, key: str, seconds: int) -> bool:
        return True

    async def zadd(self, key: str, mapping: dict[str, float]) -> int:
        self.zsets.setdefault(key, {}).update(mapping)
        return len(mapping)

    async def zrangebyscore(self, key: str, low: float, high: float) -> list[str]:
        return [m for m, s in sorted(self.zsets.get(key, {}).items(), key=lambda kv: kv[1]) if low <= s <= high]

    async def zrem(self, key: str, member: str) -> int:
        return 1 if self.zsets.get(key, {}).pop(member, None) is not None else 0

    async def hincrby(self, key: str, field: str, amount: int) -> int:
        row = self.hashes.setdefault(key, {})
        row[field] = str(int(row.get(field, "0")) + amount)
        return int(row[field])

    async def hsetnx(self, key: str, field: str, value: str) -> int:
        row = self.hashes.setdefault(key, {})
        if field in row:
            return 0
        row[field] = value
        return 1

    async def hset(self, key: str, mapping: dict[str, str]) -> int:
        self.hashes.setdefault(key, {}).update(mapping)
        return len(mapping)

    async def hgetall(self, key: str) -> dict[str, str]:
        return dict(self.hashes.get(key, {}))


@pytest.fixture
def redis(monkeypatch: pytest.MonkeyPatch) -> FakeRedis:
    client = FakeRedis()

    async def _redis() -> FakeRedis:
        return client

    monkeypatch.setattr(drops, "_redis", _redis)
    return client


_OPENED = {"case_id": "c1", "owner_fleet": "ctem-loop"}


async def test_a_dropped_case_opening_arms_one_short_catch_up_per_owner(redis: FakeRedis) -> None:
    assert await drops.record_drop("a1", "ctem_case.opened", _OPENED) is True
    # A second drop within the window arms nothing new.
    assert await drops.record_drop("a1", "ctem_case.opened", {**_OPENED, "case_id": "c2"}) is False
    assert list(redis.zsets[drops.DUE_KEY]) == ["ctem-loop"]
    # Another owner gets its own.
    assert await drops.record_drop("a2", "ctem_case.opened", {"case_id": "c3", "owner_fleet": "fleet:x"}) is True
    assert set(redis.zsets[drops.DUE_KEY]) == {"ctem-loop", "fleet:x"}


async def test_a_stalled_drop_is_counted_and_arms_no_catch_up(redis: FakeRedis) -> None:
    # The stall sweep raises its own event again: only an opening is caught up by the routing.
    assert await drops.record_drop("a1", "ctem_case.stalled", _OPENED) is False
    assert drops.DUE_KEY not in redis.zsets
    assert redis.hashes[f"{drops.DROPS_KEY_PREFIX}a1"]["count"] == "1"


async def test_the_short_catch_up_comes_due_minutes_later_not_at_the_sweep(redis: FakeRedis) -> None:
    await drops.arm("ctem-loop", now=1000.0)
    assert await drops.due_owners(now=1000.0 + drops.SHORT_CATCH_UP_SECONDS - 1) == []
    assert await drops.due_owners(now=1000.0 + drops.SHORT_CATCH_UP_SECONDS) == ["ctem-loop"]
    # Taken once: a second replica reading the same window gets nothing.
    assert await drops.due_owners(now=1000.0 + drops.SHORT_CATCH_UP_SECONDS) == []
    assert 120 <= drops.SHORT_CATCH_UP_SECONDS <= 300


async def test_the_short_pass_catches_up_that_owner_and_arms_again_while_cases_wait(
    redis: FakeRedis, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[set[str] | None] = []

    async def catch_up(*, only: set[str] | None = None, outcome: dict[str, int] | None = None, **_kw: Any) -> int:
        calls.append(only)
        assert outcome is not None
        outcome.update(planned=40, left=25)  # headroom for 15 of them
        return 15

    monkeypatch.setattr(routing, "catch_up", catch_up)
    await drops.arm("ctem-loop", now=0.0)
    raised = await drops.run_due(now=float(drops.SHORT_CATCH_UP_SECONDS))
    assert raised == {"ctem-loop": 15}
    assert calls == [{"ctem-loop"}]
    # 25 left for headroom: armed again for the next window, the waiting count kept for the finding.
    assert "ctem-loop" in redis.zsets[drops.DUE_KEY]
    assert redis.data[f"{drops.WAITING_KEY_PREFIX}ctem-loop"] == "25"


async def test_an_owner_with_nothing_left_is_not_armed_again(redis: FakeRedis, monkeypatch: pytest.MonkeyPatch) -> None:
    async def catch_up(*, only: set[str] | None = None, outcome: dict[str, int] | None = None, **_kw: Any) -> int:
        assert outcome is not None
        outcome.update(planned=7, left=0)
        return 7

    monkeypatch.setattr(routing, "catch_up", catch_up)
    await drops.arm("ctem-loop", now=0.0)
    await drops.run_due(now=float(drops.SHORT_CATCH_UP_SECONDS))
    assert redis.zsets[drops.DUE_KEY] == {}


async def test_without_redis_a_drop_never_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _redis() -> Any:
        raise ConnectionError("no redis")

    monkeypatch.setattr(drops, "_redis", _redis)
    assert await drops.record_drop("a1", "ctem_case.opened", _OPENED) is False
    assert await drops.run_due() == {}
    assert await drops.dropped_bursts(["a1"]) == {}


async def test_catch_up_reports_what_it_left_for_headroom(monkeypatch: pytest.MonkeyPatch) -> None:
    # MAX_ASKS unchanged: the cases left out get no owner_requested row (no ask spent).
    import app.core.database as database
    from app.services import platform_events
    from tests.test_ctem_case_routing import _NOW, LOOP, _case

    cases = [_case("P1", i) for i in range(1, 6)]
    added: list[Any] = []

    class _Session:
        async def __aenter__(self) -> _Session:
            return self

        async def __aexit__(self, *exc: Any) -> bool:
            return False

        def add(self, row: Any) -> None:
            added.append(row)

        async def commit(self) -> None:
            return None

    async def plan(_db: Any, **_kw: Any) -> list[tuple[Any, str, int]]:
        return [(c, LOOP, 0) for c in cases]

    async def room(_db: Any) -> dict[str, int]:
        return {LOOP: 2}

    async def publish(_name: str, _data: Any, *, event_id: str | None = None) -> str | None:
        return event_id

    monkeypatch.setattr(database, "async_session", _Session)
    monkeypatch.setattr(routing, "plan_catch_up_asks", plan)
    monkeypatch.setattr(routing, "queue_headroom", room)
    monkeypatch.setattr(platform_events, "publish", publish)
    outcome: dict[str, int] = {}
    assert await routing.catch_up(only={LOOP}, now=_NOW, outcome=outcome) == 2
    assert outcome == {"planned": 5, "left": 3}
    assert len(added) == 2


async def test_the_fleet_health_finding_names_the_automation_and_the_dropped_count(redis: FakeRedis) -> None:
    for i in range(12):
        await drops.record_drop("a1", "ctem_case.opened", {**_OPENED, "case_id": f"c{i}"})
    redis.data[f"{drops.WAITING_KEY_PREFIX}ctem-loop"] = "30"
    [finding] = await signals._dropped_delivery_findings(["a1", "a-quiet"])  # type: ignore[list-item]
    assert finding.kind == "case_deliveries_dropped"
    assert finding.evidence == ["a1:12"]
    assert "12 case delivery(ies) dropped" in finding.summary and "30 case(s) still waiting" in finding.summary
    assert signals.FINDING_FIX["case_deliveries_dropped"] == signals.FIX_OWNER


async def test_no_burst_no_finding(redis: FakeRedis) -> None:
    assert await signals._dropped_delivery_findings(["a1"]) == []  # type: ignore[list-item]


async def test_deliver_records_the_drop_of_a_re_raised_event(monkeypatch: pytest.MonkeyPatch) -> None:
    import inspect

    from app.services import platform_events

    source = inspect.getsource(platform_events._deliver)
    assert "record_drop(sub.assignment_id, name, payload)" in source
    assert source.index("_record_queue_full") < source.index("record_drop")
