# SPDX-License-Identifier: Apache-2.0

"""The signal inbox drains a backlog with concurrent workers and folds superseded updates (#4280).

On ctem.one one drain pass recorded one delivery at a time out of a 1.16M backlog. Now a pass runs
``drain_workers()`` workers side by side, each its own claimed batch (``SKIP LOCKED`` keeps them
apart), and an OpenCTI update whose object has a later update waiting anywhere in the inbox is
folded into it instead of recorded. No DB: the inbox table is an in-memory double whose claim
takes rows apart, as ``SKIP LOCKED`` does.
"""

from __future__ import annotations

import asyncio
import heapq
import itertools
import time
from types import SimpleNamespace
from typing import Any

import pytest

from app.integrations.providers.opencti.deliveries import OPENCTI_EXTENSION
from app.services.ctem.cases import inbox_drain
from app.services.ctem.scoping import gate_reads
from app.services.ctem.signals import signal_inbox as inbox


class _Table:
    """The inbox rows; a claim takes the oldest live rows under a lease, as ``SKIP LOCKED`` does.

    A row leaves the inbox only when deleted. A claimed row stays under its lease (``leased``) until
    it is deleted, given back (live again) or retried (held under the retry backoff, ``held``); a row
    still under its claim lease once a pass ended was left for its lease.
    """

    def __init__(self, count: int) -> None:
        self.rows = [
            SimpleNamespace(
                id=i,
                provider="openaev",
                integration_id="i",
                event_key="update",
                payload={},
                verified=True,
                attempts=0,
                created_at=i,
            )
            for i in range(count)
        ]
        self.leased: dict[Any, Any] = {}
        self.held: dict[Any, Any] = {}
        self.dead: dict[Any, Any] = {}
        self.deleted: list[Any] = []

    def depth(self) -> int:
        """The live rows, claimable again."""
        return len(self.rows)

    def total(self) -> int:
        """Every row still in the inbox: live, under a lease, held for a retry or dead-lettered."""
        return len(self.rows) + len(self.leased) + len(self.held) + len(self.dead)

    async def claim(self, _db: Any, limit: int, **_k: Any) -> list[Any]:
        taken, self.rows = self.rows[:limit], self.rows[limit:]
        self.leased.update((row.id, row) for row in taken)
        return taken

    async def delete(self, row_id: Any) -> None:
        del self.leased[row_id]
        self.deleted.append(row_id)

    async def give_back(self, row_ids: list[Any]) -> None:
        back = [self.leased.pop(row_id) for row_id in row_ids]
        self.rows = sorted(self.rows + back, key=lambda row: row.created_at)

    async def retry(self, row_id: Any, _error: str) -> None:
        self.held[row_id] = self.leased.pop(row_id)

    async def dead_letter(self, row_id: Any, _error: str) -> None:
        self.dead[row_id] = self.leased.pop(row_id)


class _Session:
    async def __aenter__(self) -> _Session:
        return self

    async def __aexit__(self, *_exc: Any) -> bool:
        return False

    async def commit(self) -> None:
        return None


def _patch(monkeypatch: pytest.MonkeyPatch, table: _Table, record: Any, workers: int) -> None:
    from app.core import database

    async def ready(_deadline: float) -> bool:
        return True

    monkeypatch.setattr(database, "async_session", lambda: _Session())
    monkeypatch.setattr(inbox, "claim", table.claim)
    monkeypatch.setattr(inbox_drain, "record", record)
    monkeypatch.setattr(inbox, "_delete_many", lambda ids, _one=table.delete: asyncio.gather(*(_one(i) for i in ids)))
    monkeypatch.setattr(inbox, "_give_back", table.give_back)
    monkeypatch.setattr(inbox, "_retry", table.retry)
    monkeypatch.setattr(inbox, "_dead_letter", table.dead_letter)
    monkeypatch.setattr(gate_reads, "cached_reads_ready", ready)
    monkeypatch.setattr(inbox, "DRAIN_WORKERS", workers)
    monkeypatch.setattr(inbox, "_record_seconds", inbox.INITIAL_RECORD_SECONDS)


class _VirtualClock:
    """A monotonic clock that moves only once every recording in flight waits on it.

    A recording costs *seconds* of this clock, not of the runner's: the workers overlap their waits as
    on a real recorder, and a loaded runner (CPU stolen between two rows) changes nothing, so the
    throughput the pass measures is exact. The clock jumps to the earliest wake-up once the event loop
    has run every task that was ready (``IDLE_TURNS`` loop turns with nothing to wake).
    """

    IDLE_TURNS = 50

    def __init__(self) -> None:
        self.now = 1000.0
        self._sleepers: list[tuple[float, int, asyncio.Future[None]]] = []
        self._order = itertools.count()

    def monotonic(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        woken: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        heapq.heappush(self._sleepers, (self.now + seconds, next(self._order), woken))
        await woken

    async def run(self) -> None:
        while True:
            for _ in range(self.IDLE_TURNS):
                await asyncio.sleep(0)
            if not self._sleepers:
                continue
            self.now = self._sleepers[0][0]
            while self._sleepers and self._sleepers[0][0] <= self.now:
                _, _, woken = heapq.heappop(self._sleepers)
                if not woken.done():
                    woken.set_result(None)


def test_the_workers_are_bounded_by_the_intake_pool(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.core.config import settings

    monkeypatch.setattr(inbox, "DRAIN_WORKERS", 4)
    monkeypatch.setattr(settings, "ctem_signal_intake_db_pool_size", 2)
    assert inbox.drain_workers() == 2
    monkeypatch.setattr(settings, "ctem_signal_intake_db_pool_size", 16)
    assert inbox.drain_workers() == 4
    monkeypatch.setattr(settings, "ctem_signal_intake_db_pool_size", 0)
    assert inbox.drain_workers() == 1


async def test_workers_record_side_by_side_and_never_the_same_row(monkeypatch: pytest.MonkeyPatch) -> None:
    table = _Table(400)
    running = 0
    peak = 0

    async def record(*_a: Any, **_k: Any) -> bool:
        nonlocal running, peak
        running += 1
        peak = max(peak, running)
        await asyncio.sleep(0.001)
        running -= 1
        return True

    _patch(monkeypatch, table, record, workers=4)
    totals = await inbox_drain.drain_within(limit=50, deadline=time.monotonic() + 30.0)
    assert peak == 4
    assert totals["recorded"] == 400 and table.depth() == 0
    assert sorted(table.deleted) == list(range(400))


async def test_four_workers_drain_a_slow_backlog_faster_than_one(monkeypatch: pytest.MonkeyPatch) -> None:
    """The same budget and per-delivery cost: the throughput scales with the workers, nothing is lost.

    The pass runs on a virtual clock (:class:`_VirtualClock`): a wall-clock ratio failed on a loaded
    CI runner (324 against 2 x 205 recorded).
    """
    drained: dict[int, int] = {}
    for workers in (1, 4):
        clock = _VirtualClock()

        async def record(*_a: Any, _clock: _VirtualClock = clock, **_k: Any) -> bool:
            await _clock.sleep(0.002)
            return True

        table = _Table(5000)
        _patch(monkeypatch, table, record, workers=workers)
        virtual = SimpleNamespace(
            monotonic=clock.monotonic, process_time=time.process_time, thread_time=time.thread_time
        )
        for module in (inbox, inbox_drain):
            monkeypatch.setattr(module, "time", virtual)
        # The recording window is the budget past the timeout, 0.5 s of the virtual clock; the timeout itself
        # runs on the loop's real clock and stays far above the few loop turns a virtual recording takes.
        monkeypatch.setattr(inbox, "RECORD_TIMEOUT_SECONDS", 1.0)
        ticker = asyncio.create_task(clock.run())
        try:
            totals = await inbox_drain.drain_within(limit=50, deadline=clock.monotonic() + 1.5)
        finally:
            ticker.cancel()
        drained[workers] = totals["recorded"]
        # Nothing lost: a row leaves the inbox only recorded and deleted; one whose recording timed out is
        # held for its retry, the rest are live again; none is left under its claim lease.
        assert len(table.deleted) == totals["recorded"]
        assert len(table.held) == totals["retried"] and not table.dead and not table.leased
        assert totals["recorded"] + table.total() == 5000
    assert drained[4] > 2 * drained[1] > 0, drained


async def test_the_backlog_depth_falls_at_every_pass(monkeypatch: pytest.MonkeyPatch) -> None:
    """#4280 acceptance, scaled: a backlog only shrinks, pass after pass, at a measured rate."""

    async def record(*_a: Any, **_k: Any) -> bool:
        await asyncio.sleep(0)
        return True

    table = _Table(20_000)
    _patch(monkeypatch, table, record, workers=4)
    monkeypatch.setattr(inbox, "RECORD_TIMEOUT_SECONDS", 0.05)
    depths = [table.depth()]
    recorded = [0]
    while table.depth():
        totals = await inbox_drain.drain_within(limit=200, deadline=time.monotonic() + 0.2)
        depths.append(table.depth())
        recorded.append(totals["recorded"])
        assert len(depths) < 200, "the backlog stopped falling"
    # A pass starved of time (a loaded runner) claims nothing or gives its rows back: the depth never rises.
    assert all(later <= earlier for earlier, later in itertools.pairwise(depths))
    # A pass that records shrinks the backlog, the rows it deferred live again.
    passes = zip(itertools.pairwise(depths), recorded[1:], strict=True)
    assert all(later < earlier for (earlier, later), count in passes if count)
    assert sum(recorded) + len(table.held) == 20_000 and not table.leased


def _opencti(row_id: Any, object_id: str, created_at: Any) -> tuple[Any, ...]:
    payload = {"data": {"id": f"indicator--{object_id}", "extensions": {OPENCTI_EXTENSION: {"id": object_id}}}}
    return (row_id, "opencti", "i", "update", payload, True, 0, created_at)


class _Latest:
    """Answers the latest live update of each object the batch names."""

    def __init__(self, latest: list[tuple[str | None, Any]], fail: bool = False) -> None:
        self.latest = latest
        self.fail = fail
        self.statements: list[Any] = []

    async def __aenter__(self) -> _Latest:
        return self

    async def __aexit__(self, *_exc: Any) -> bool:
        return False

    async def execute(self, statement: Any) -> Any:
        if self.fail:
            raise ConnectionError("database down")
        self.statements.append(statement)
        return SimpleNamespace(all=lambda: self.latest)


async def test_an_update_superseded_by_a_later_one_in_the_backlog_is_folded(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.core import database

    batch = [_opencti(1, "a", 10), _opencti(2, "b", 11), (3, "openaev", "i", "update", {}, True, 0, 12)]
    key_a = inbox._object_key("opencti", "i", "update", batch[0][4])
    key_b = inbox._object_key("opencti", "i", "update", batch[1][4])
    # Object a has a later update waiting (created at 99); b's latest is the row itself.
    session = _Latest([(key_a, 99), (key_b, 11)])
    monkeypatch.setattr(database, "async_session", lambda: session)
    assert await inbox._superseded(batch) == {1}
    sql = str(session.statements[0])
    assert "dead_lettered_at IS NULL" in sql and "GROUP BY ctem_signal_inbox.object_key" in sql


async def test_a_failed_read_of_the_later_updates_folds_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.core import database

    monkeypatch.setattr(database, "async_session", lambda: _Latest([], fail=True))
    assert await inbox._superseded([_opencti(1, "a", 10)]) == set()


async def test_a_batch_with_no_opencti_object_reads_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.core import database

    def _never() -> Any:
        raise AssertionError("no read for a batch with no object key")

    monkeypatch.setattr(database, "async_session", _never)
    assert await inbox._superseded([(1, "openaev", "i", "update", {}, True, 0, 1)]) == set()


async def test_accept_stores_the_object_key(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.core import database

    added: list[Any] = []

    class _Db(_Session):
        def add(self, row: Any) -> None:
            added.append(row)

    monkeypatch.setattr(database, "async_session", lambda: _Db())
    payload = _opencti(1, "a", 1)[4]
    await inbox.accept("opencti", "i", "update", payload, verified=True)
    await inbox.accept("opencti", "i", "delete", payload, verified=True)
    assert added[0].object_key == inbox._object_key("opencti", "i", "update", payload)
    assert added[1].object_key is None


async def test_the_pass_settings_name_the_workers() -> None:
    from app.services.ctem.scheduling import pass_runs as ctem_pass_runs

    assert ctem_pass_runs.signal_inbox_settings()["workers"] == inbox.drain_workers()
