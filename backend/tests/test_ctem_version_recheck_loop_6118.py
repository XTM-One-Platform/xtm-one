# SPDX-License-Identifier: Apache-2.0

"""#6118: the version recheck of #5700 never blocks the worker event loop.

It matched every reference of up to 5000 parked signals against the products of an endpoint read on
the loop, in each of up to 50 rounds that rescanned the same candidates: the worker loop stalled 30 to
156 s and Platform Health reported "Worker absent". The matching now runs in the bulk CPU lane under a
wall-time budget, memoised per reference, and a round reads on after what the round before it read.
"""

from __future__ import annotations

import asyncio
import threading
import time
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from app.services.ctem.scoping import scope_gate_store as store

SIGNALS = 5000
PRODUCTS = 2000
SINCE = datetime(2026, 12, 18, tzinfo=UTC)


def _products() -> list[str]:
    return [f"Vendor{i % 97} Product{i} Suite" for i in range(PRODUCTS)]


def _candidates() -> list[tuple[Any, ...]]:
    start = datetime(2026, 12, 1, tzinfo=UTC)
    rows = []
    for i in range(SIGNALS):
        # Distinct references naming no product: every candidate is read and matched, none decided.
        refs = [f"Other{i} Library {i % 13}", f"cpe:2.3:a:other{i}:tool{i}:*:*:*:*:*:*:*:*"]
        rows.append((uuid.uuid4(), start + timedelta(seconds=i), refs, [f"Thing {i}"]))
    return rows


class _Result:
    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    def all(self) -> list[Any]:
        return self._rows

    def scalars(self) -> list[Any]:
        return self._rows


class _PagedDb:
    """Serves the scan pages after the keyset its query names (read from the matcher the test holds)."""

    def __init__(self, rows: list[tuple[Any, ...]], matcher: store.VersionRecheckMatcher) -> None:
        self.rows = rows
        self.matcher = matcher
        self.served = 0
        self.position = 0

    async def execute(self, statement: Any) -> _Result:
        if len(statement.column_descriptions) == 1:
            return _Result([])
        limit = int(statement._limit_clause.value)
        page = self.rows[self.position : self.position + limit]
        self.position += len(page)
        self.served += len(page)
        await asyncio.sleep(0)
        return _Result(page)


@pytest.fixture(autouse=True)
def _no_lane_accounting(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services.ctem.core import cpu_lanes

    monkeypatch.setattr(cpu_lanes, "add_lane_cpu", lambda *_a, **_k: None)


@pytest.mark.asyncio
async def test_a_recheck_over_5000_signals_and_2000_products_keeps_the_loop_responsive() -> None:
    matcher = store.VersionRecheckMatcher(_products())
    db = _PagedDb(_candidates(), matcher)
    gaps: list[float] = []
    stop = asyncio.Event()

    async def _heartbeat() -> None:
        last = time.monotonic()
        while not stop.is_set():
            await asyncio.sleep(0.01)
            now = time.monotonic()
            gaps.append(now - last)
            last = now

    beat = asyncio.ensure_future(_heartbeat())
    try:
        counts = await store.recheck_version_unverified(
            db,  # type: ignore[arg-type]
            organization_id=uuid.uuid4(),
            products=matcher.products,
            since=SINCE,
            batch=100,
            matcher=matcher,
        )
    finally:
        stop.set()
        await beat
    assert counts == {}
    assert db.served > 0
    assert gaps and max(gaps) < 1.0, f"event loop stalled {max(gaps):.2f} s"
    # The read position moved to the last candidate read: the next round reads on, never rescans.
    assert matcher.after is not None
    assert matcher.after == (db.rows[db.served - 1][1], db.rows[db.served - 1][0])
    # Fewer than the batch found and the call stopped by its budget or scan cap: the round is unfinished.
    assert matcher.unfinished is True


@pytest.mark.asyncio
async def test_a_round_that_reads_every_candidate_is_finished() -> None:
    matcher = store.VersionRecheckMatcher(["Google Chrome"])
    rows = [(uuid.uuid4(), SINCE - timedelta(days=1, seconds=-i), ["Mozilla Firefox"], None) for i in range(3)]
    counts = await store.recheck_version_unverified(
        _PagedDb(rows, matcher),  # type: ignore[arg-type]
        organization_id=uuid.uuid4(),
        products=matcher.products,
        since=SINCE,
        batch=100,
        matcher=matcher,
    )
    assert counts == {}
    assert matcher.unfinished is False


class _Nested:
    async def __aenter__(self) -> None:
        return None

    async def __aexit__(self, *_exc: Any) -> bool:
        return False


class _SyncDb:
    async def flush(self) -> None:
        return None

    def begin_nested(self) -> _Nested:
        return _Nested()


@pytest.mark.asyncio
async def test_the_sync_keeps_rechecking_after_a_round_the_budget_cut(monkeypatch: pytest.MonkeyPatch) -> None:
    """Review of #6122: a cut round (fewer than the batch, ``unfinished``) never ends the sync's rounds."""
    from app.services import organizations
    from app.services.inventory import sync as inventory_sync

    class _Primary:
        id = uuid.uuid4()

    async def _primary(_db: Any) -> _Primary:
        return _Primary()

    rounds: list[int] = []
    script = [(0, True), (0, True), (2, False)]

    async def _recheck(_db: Any, *, matcher: store.VersionRecheckMatcher, **_kw: Any) -> dict[str, int]:
        decided, unfinished = script[len(rounds)]
        rounds.append(decided)
        matcher.unfinished = unfinished
        return {"validated": decided} if decided else {}

    monkeypatch.setattr(organizations, "get_primary", _primary)
    monkeypatch.setattr(store, "recheck_version_unverified", _recheck)
    counts = await inventory_sync._recheck_version_unverified(_SyncDb(), ["Google Chrome"])  # type: ignore[arg-type]
    assert rounds == [0, 0, 2]
    assert counts == {"validated": 2}


def test_the_matching_runs_off_the_event_loop_thread(monkeypatch: pytest.MonkeyPatch) -> None:
    threads: list[int] = []
    pick = store.VersionRecheckMatcher.pick

    def _spy(self: store.VersionRecheckMatcher, *args: Any, **kwargs: Any) -> Any:
        threads.append(threading.get_ident())
        return pick(self, *args, **kwargs)

    monkeypatch.setattr(store.VersionRecheckMatcher, "pick", _spy)
    matcher = store.VersionRecheckMatcher(["Google Chrome"])
    rows = [(uuid.uuid4(), SINCE - timedelta(days=1), ["Mozilla Firefox"], None)]

    async def _run() -> int:
        await store.recheck_version_unverified(
            _PagedDb(rows, matcher),  # type: ignore[arg-type]
            organization_id=uuid.uuid4(),
            products=matcher.products,
            since=SINCE,
            matcher=matcher,
        )
        return threading.get_ident()

    loop_thread = asyncio.run(_run())
    assert threads and all(t != loop_thread for t in threads)


def test_a_reference_is_matched_once_per_run() -> None:
    matcher = store.VersionRecheckMatcher(["Google Chrome"])
    calls: list[str] = []
    assert matcher.names(["Google Chrome"]) is True
    index = matcher._index
    original = index.any_match

    def _counting(ref: Any) -> bool:
        calls.append(str(ref))
        return bool(original(ref))

    index.any_match = _counting
    assert matcher.names(["Google Chrome", "", None]) is True
    assert matcher.names(["Zoom"]) is False
    assert matcher.names(["Zoom"]) is False
    assert calls == ["Zoom"]


def test_pick_stops_at_the_wanted_count_and_on_the_budget() -> None:
    matcher = store.VersionRecheckMatcher(["Google Chrome"])
    t = SINCE - timedelta(days=1)
    page = [(uuid.uuid4(), t + timedelta(seconds=i), ["Google Chrome"], None) for i in range(5)]
    ids, last, read_all = matcher.pick(page, 2)
    assert ids == [page[0][0], page[1][0]]
    assert last == (page[1][1], page[1][0])
    assert read_all is False
    ids, last, read_all = matcher.pick(page, 10, budget_s=-1.0)
    assert len(ids) == 1 and read_all is False
    ids, last, read_all = matcher.pick(page, 10)
    assert len(ids) == 5 and read_all is True
    # A reference list that is not a list is read as none.
    assert matcher.pick([(uuid.uuid4(), t, "Google Chrome", {"x": 1})], 10)[0] == []
