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
import itertools
import time
from types import SimpleNamespace
from typing import Any

import pytest

from app.services import ctem_signal_inbox as inbox
from app.services.ctem_signal_listeners import OPENCTI_EXTENSION


class _Table:
    """The live inbox rows; a claim takes the oldest rows no other worker holds."""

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
        self.deleted: list[Any] = []
        self.given_back: list[Any] = []

    def depth(self) -> int:
        return len(self.rows)

    async def claim(self, _db: Any, limit: int, **_k: Any) -> list[Any]:
        taken, self.rows = self.rows[:limit], self.rows[limit:]
        return taken

    async def delete(self, row_id: Any) -> None:
        self.deleted.append(row_id)

    async def give_back(self, row_ids: list[Any]) -> None:
        self.given_back.extend(row_ids)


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
    monkeypatch.setattr(inbox, "record", record)
    monkeypatch.setattr(inbox, "_delete_many", lambda ids, _one=table.delete: asyncio.gather(*(_one(i) for i in ids)))
    monkeypatch.setattr(inbox, "_give_back", table.give_back)
    monkeypatch.setattr(inbox, "_gate_reads_ready", ready)
    monkeypatch.setattr(inbox, "DRAIN_WORKERS", workers)
    monkeypatch.setattr(inbox, "_record_seconds", inbox.INITIAL_RECORD_SECONDS)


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
    totals = await inbox.drain_within(limit=50, deadline=time.monotonic() + 30.0)
    assert peak == 4
    assert totals["recorded"] == 400 and table.depth() == 0
    assert sorted(table.deleted) == list(range(400))


async def test_four_workers_drain_a_slow_backlog_faster_than_one(monkeypatch: pytest.MonkeyPatch) -> None:
    """The same budget and per-delivery cost: the throughput scales with the workers, nothing is lost."""

    async def record(*_a: Any, **_k: Any) -> bool:
        await asyncio.sleep(0.002)
        return True

    drained: dict[int, int] = {}
    for workers in (1, 4):
        table = _Table(5000)
        _patch(monkeypatch, table, record, workers=workers)
        monkeypatch.setattr(inbox, "RECORD_TIMEOUT_SECONDS", 0.05)
        totals = await inbox.drain_within(limit=50, deadline=time.monotonic() + 0.5)
        drained[workers] = totals["recorded"]
        # Nothing lost: every claimed row is recorded and deleted, or given back.
        assert totals["recorded"] + totals["deferred"] + table.depth() == 5000
        assert len(table.deleted) == totals["recorded"]
    assert drained[4] > 2 * drained[1] > 0


async def test_the_backlog_depth_falls_at_every_pass(monkeypatch: pytest.MonkeyPatch) -> None:
    """#4280 acceptance, scaled: a backlog only shrinks, pass after pass, at a measured rate."""

    async def record(*_a: Any, **_k: Any) -> bool:
        await asyncio.sleep(0)
        return True

    table = _Table(20_000)
    _patch(monkeypatch, table, record, workers=4)
    monkeypatch.setattr(inbox, "RECORD_TIMEOUT_SECONDS", 0.05)
    depths = [table.depth()]
    while table.depth():
        await inbox.drain_within(limit=200, deadline=time.monotonic() + 0.2)
        depths.append(table.depth())
        assert len(depths) < 200, "the backlog stopped falling"
    assert all(later < earlier for earlier, later in itertools.pairwise(depths))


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
    from app.services import ctem_pass_runs

    assert ctem_pass_runs.signal_inbox_settings()["workers"] == inbox.drain_workers()
