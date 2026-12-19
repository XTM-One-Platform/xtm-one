"""The platform object counts are served from a background cache, never counted while the caller waits (#6248)."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from app.services.platform_insights import object_counts

pytestmark = pytest.mark.asyncio


Store = tuple[dict[str, Any], list[int]]


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> Iterator[Store]:
    """The Redis store as a dict; the scheduled refreshes recorded, never run."""
    stored: dict[str, Any] = {}
    scheduled: list[int] = []

    async def _read() -> Any:
        return stored.get("value")

    async def _write(value: dict[str, Any]) -> None:
        stored["value"] = value

    monkeypatch.setattr(object_counts, "_read_store", _read)
    monkeypatch.setattr(object_counts, "_write_store", _write)
    monkeypatch.setattr(object_counts, "refresh_soon", lambda: scheduled.append(1))
    yield stored, scheduled


async def test_a_cold_cache_answers_no_figures_never_zeros_and_schedules_a_refresh(store: Store) -> None:
    _stored, scheduled = store
    snapshot = await object_counts.cached()
    assert snapshot["counts"] is None and snapshot["as_of"] is None
    assert scheduled == [1]
    assert "never zero" in str(object_counts.caveat(snapshot))


async def test_fresh_figures_are_served_with_their_age_and_no_refresh(store: Store) -> None:
    stored, scheduled = store
    now = datetime.now(UTC)
    stored["value"] = {
        "as_of": (now - timedelta(seconds=30)).isoformat(),
        "counts": {"agent": 3},
        "estimated": ["conversation"],
        "stale": [],
    }
    snapshot = await object_counts.cached(now=now)
    assert snapshot["counts"] == {"agent": 3}
    assert snapshot["age_seconds"] == 30
    assert scheduled == []
    words = str(object_counts.caveat(snapshot))
    assert stored["value"]["as_of"] in words and "conversation" in words


async def test_old_figures_are_still_served_and_a_refresh_is_scheduled(store: Store) -> None:
    stored, scheduled = store
    now = datetime.now(UTC)
    old = now - timedelta(seconds=object_counts.REFRESH_INTERVAL_SECONDS + 60)
    stored["value"] = {"as_of": old.isoformat(), "counts": {"agent": 3}, "estimated": [], "stale": []}
    snapshot = await object_counts.cached(now=now)
    assert snapshot["counts"] == {"agent": 3}
    assert scheduled == [1]


async def test_a_failed_refresh_keeps_the_last_figures_and_logs_an_error(
    store: Store, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    stored, _scheduled = store
    last = {"as_of": "2026-12-19T06:00:00+00:00", "counts": {"agent": 3}, "estimated": [], "stale": []}
    stored["value"] = last

    def _broken_session() -> None:
        raise ConnectionError("primary unreachable")

    import app.core.database as database

    monkeypatch.setattr(database, "async_session", _broken_session)
    with caplog.at_level("ERROR", logger=object_counts.__name__):
        answered = await object_counts.refresh()
    assert answered == last
    assert stored["value"] == last
    assert any("refresh failed" in record.getMessage() for record in caplog.records)


async def test_a_refresh_in_flight_is_never_started_twice_in_one_process(monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio

    started: list[int] = []
    release = asyncio.Event()

    async def _slow_refresh() -> None:
        started.append(1)
        await release.wait()

    monkeypatch.setattr(object_counts, "refresh_with_lease", _slow_refresh)
    monkeypatch.setattr(object_counts, "_pending", set())
    object_counts.refresh_soon()
    object_counts.refresh_soon()
    object_counts.refresh_soon()
    await asyncio.sleep(0)
    assert started == [1]
    release.set()
    await asyncio.gather(*object_counts._pending)


async def test_without_redis_the_lease_is_taken_once_per_period_by_the_process(monkeypatch: pytest.MonkeyPatch) -> None:
    import app.core.redis as redis_module

    async def _unreachable() -> Any:
        raise ConnectionError("redis unreachable")

    monkeypatch.setattr(redis_module, "redis_client", _unreachable)
    monkeypatch.setattr(object_counts, "_local_lease_at", None)
    clock = [1000.0]
    from types import SimpleNamespace

    # A clock of its own, never the event loop's.
    monkeypatch.setattr(object_counts, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    assert await object_counts.take_lease() is True
    assert await object_counts.take_lease() is False
    clock[0] += object_counts._LEASE_SECONDS + 1
    assert await object_counts.take_lease() is True
