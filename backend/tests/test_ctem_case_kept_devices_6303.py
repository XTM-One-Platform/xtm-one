# SPDX-License-Identifier: Apache-2.0

"""#6303: the device list kept for the case page (``kept_devices``): who shares it, when it is read again."""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from app.services.ctem.cases import kept_devices, view_generation
from tests.test_ctem_cases_view_cache import FakeRedis

NOW = datetime(2026, 12, 30, 10, 0, tzinfo=UTC)
CASE = uuid.uuid4()
ANA, BEN = "ana", "ben"


@pytest.fixture(autouse=True)
def redis(monkeypatch: pytest.MonkeyPatch) -> Iterator[FakeRedis]:
    client = FakeRedis()

    async def own_redis() -> Any:
        return client

    monkeypatch.setattr(view_generation, "redis", own_redis)
    monkeypatch.setattr(kept_devices, "_reading", {})
    monkeypatch.setattr(kept_devices, "_slots", None)
    yield client


def _issue(n: int, source: str = "signal", **extra: Any) -> dict[str, Any]:
    return {"source": source, "external_id": f"i-{n}", "assets": [f"host-{n}"], **extra}


def _want(*issues: dict[str, Any], viewer: str = ANA, updated: datetime = NOW, events: Any = ()) -> kept_devices.Wanted:
    case = SimpleNamespace(id=CASE, updated_at=updated)
    history = [SimpleNamespace(id=i, actor=actor) for i, actor in events]
    return kept_devices.wanted(case, {"issues": list(issues)}, history, viewer)


class Devices:
    """The live read: counts its calls, answers its number, and waits for ``gate`` when one is set."""

    def __init__(self) -> None:
        self.calls = 0
        self.gate: asyncio.Event | None = None
        self.fails = False

    async def __call__(self) -> dict[str, Any]:
        self.calls += 1
        number = self.calls
        if self.gate is not None:
            await self.gate.wait()
        if self.fails:
            raise RuntimeError("inventory down")
        return {"n": number}


async def _settle() -> None:
    while kept_devices._reading:
        await asyncio.gather(*kept_devices._reading.values())
        await asyncio.sleep(0)


def _older(client: FakeRedis, want: kept_devices.Wanted, seconds: float) -> None:
    entry = json.loads(client.data[want.key])
    entry["as_of"] = (datetime.now(UTC) - timedelta(seconds=seconds)).isoformat()
    client.data[want.key] = json.dumps(entry)


def test_two_viewers_who_see_different_issues_never_share_an_entry() -> None:
    both, one = _want(_issue(1), _issue(2)), _want(_issue(1), viewer=BEN)
    assert both.key != one.key
    restricted = _want(_issue(1), {"restricted": True}, viewer=BEN)
    assert restricted.key not in {both.key, one.key}


def test_viewers_of_the_same_signals_share_an_entry_and_product_issues_bind_it_to_the_viewer() -> None:
    assert _want(_issue(1), _issue(2)).key == _want(_issue(2), _issue(1), viewer=BEN).key
    product = _issue(1, source="a-product")
    assert _want(product).key != _want(product, viewer=BEN).key


def test_an_unknown_issue_field_splits_the_entries_and_a_score_does_not() -> None:
    assert _want(_issue(1, epss=0.1)).key == _want(_issue(1, epss=0.9)).key
    assert _want(_issue(1, field_added_later="a")).key != _want(_issue(1, field_added_later="b")).key


async def test_a_repeat_open_reads_nothing_and_an_old_entry_is_served_then_read_behind(redis: FakeRedis) -> None:
    want, live = _want(_issue(1)), Devices()
    answer, status = await kept_devices.read(want, live, budget=5)
    assert (answer, status["state"]) == ({"n": 1}, "current")
    # Another worker: nothing in memory, the same Redis.
    kept_devices._reading.clear()
    answer, status = await kept_devices.read(want, live, budget=5)
    assert (answer, status["state"], live.calls) == ({"n": 1}, "current", 1)

    _older(redis, want, 3600)
    answer, status = await kept_devices.read(want, live, budget=5)
    assert (answer, status["state"]) == ({"n": 1}, "updating")
    assert datetime.now(UTC) - datetime.fromisoformat(status["as_of"]) > timedelta(minutes=59)
    await _settle()
    as_of = json.loads(redis.data[want.key])["as_of"]
    assert await kept_devices.read(want, live, budget=5) == (
        {"n": 2},
        {"state": "current", "as_of": as_of, "failed_at": None},
    )


async def test_a_case_changed_since_is_served_and_read_behind() -> None:
    live = Devices()
    await kept_devices.read(_want(_issue(1)), live, budget=5)
    changed = _want(_issue(1), updated=NOW + timedelta(minutes=1))
    assert (await kept_devices.read(changed, live, budget=5))[1]["state"] == "updating"
    await _settle()
    assert (await kept_devices.read(changed, live, budget=5))[1]["state"] == "current"


async def test_a_first_open_waits_its_budget_then_answers_pending_and_the_read_goes_on() -> None:
    want, live = _want(_issue(1)), Devices()
    live.gate = asyncio.Event()
    answer, status = await kept_devices.read(want, live, budget=0.01)
    assert (answer, status) == (None, {"state": "pending", "as_of": None, "failed_at": None})
    live.gate.set()
    await _settle()
    answer, status = await kept_devices.read(want, live, budget=0.01)
    assert (answer, status["state"], live.calls) == ({"n": 1}, "current", 1)


async def test_twenty_concurrent_opens_on_two_workers_start_one_read(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(kept_devices, "_POLL_SECONDS", 0.001)
    want, live = _want(_issue(1)), Devices()
    live.gate = asyncio.Event()
    first = [asyncio.create_task(kept_devices.read(want, live, budget=30)) for _ in range(10)]
    while not live.calls:
        await asyncio.sleep(0)
    held = [*kept_devices._reading.values()]
    monkeypatch.setattr(kept_devices, "_reading", {})  # the second worker's own memory
    second = [asyncio.create_task(kept_devices.read(want, live, budget=30)) for _ in range(10)]
    await asyncio.sleep(0.01)
    live.gate.set()
    answers = await asyncio.gather(*first, *second)
    await asyncio.gather(*held)
    assert live.calls == 1
    assert [a for a, _ in answers] == [{"n": 1}] * 20


async def test_a_failed_read_is_said_and_not_repeated_at_once(redis: FakeRedis) -> None:
    want, live = _want(_issue(1)), Devices()
    live.fails = True
    answer, status = await kept_devices.read(want, live, budget=5)
    assert (answer, status["state"]) == (None, "failed")
    assert status["failed_at"]
    await kept_devices.read(want, live, budget=5)
    assert live.calls == 1

    live.fails = False
    redis.data[want.failed_key] = (datetime.now(UTC) - timedelta(minutes=5)).isoformat()
    assert (await kept_devices.read(want, live, budget=5))[1]["state"] == "current"
    assert want.failed_key not in redis.data


async def test_a_failed_refresh_keeps_the_old_list_and_never_calls_it_current(redis: FakeRedis) -> None:
    want, live = _want(_issue(1)), Devices()
    await kept_devices.read(want, live, budget=5)
    _older(redis, want, 3600)
    live.fails = True
    await kept_devices.read(want, live, budget=5)
    await _settle()
    answer, status = await kept_devices.read(want, live, budget=5)
    assert (answer, status["state"]) == ({"n": 1}, "failed")


async def test_an_issue_joined_serves_the_previous_list_and_an_issue_gone_does_not() -> None:
    live = Devices()
    await kept_devices.read(_want(_issue(1), _issue(2)), live, budget=5)
    answer, status = await kept_devices.read(_want(_issue(1), _issue(2), _issue(3)), live, budget=5)
    assert (answer, status["state"]) == ({"n": 1}, "updating")
    await _settle()
    # The viewer no longer sees issue 2: no list read from it is shown again.
    answer, _status = await kept_devices.read(_want(_issue(1)), live, budget=5)
    assert answer == {"n": 3}


async def test_a_list_read_during_a_product_outage_never_replaces_the_last_whole_list() -> None:
    def opened(minutes: int, unread: list[str]) -> kept_devices.Wanted:
        case = SimpleNamespace(id=CASE, updated_at=NOW + timedelta(minutes=minutes))
        issue = _issue(1, epss_source=str(minutes))
        return kept_devices.wanted(case, {"issues": [issue], "details_unavailable": unread}, [], ANA)

    live = Devices()
    await kept_devices.read(opened(0, []), live, budget=5)
    # The product is down: the last whole list first, then what can be read without it, twice.
    down = opened(1, ["a-product"])
    assert (await kept_devices.read(down, live, budget=5))[0] == {"n": 1}
    await _settle()
    assert (await kept_devices.read(down, live, budget=5))[0] == {"n": 2}
    # It answers again: the whole list, never the one read without it.
    answer, status = await kept_devices.read(opened(2, []), live, budget=5)
    assert (answer, status["state"]) == ({"n": 1}, "updating")
    await _settle()


async def test_without_redis_the_devices_are_read_live(monkeypatch: pytest.MonkeyPatch) -> None:
    async def none() -> None:
        return None

    monkeypatch.setattr(view_generation, "redis", none)
    live = Devices()
    for n in (1, 2):
        answer, status = await kept_devices.read(_want(_issue(1)), live, budget=5)
        assert (answer, status["state"]) == ({"n": n}, "current")


def test_only_the_case_page_route_reads_the_kept_list() -> None:
    """Agents, gates, tickets, closes and the consistency check read the devices live (#6303)."""
    root = Path(kept_devices.__file__).parents[3]
    readers = {
        path.relative_to(root).as_posix()
        for path in root.rglob("*.py")
        if path != Path(kept_devices.__file__) and "import kept_devices" in path.read_text(encoding="utf-8")
    }
    assert readers == {"api/v1/ctem_cases.py"}
