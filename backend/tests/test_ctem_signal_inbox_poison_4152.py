"""A delivery slow to record never holds the signal inbox (#4152).

On ctem.one four OpenCTI create deliveries took over RECORD_TIMEOUT_SECONDS on every pass:
their attempt was given back, the drain read them first again (oldest first), and the 196
deliveries behind them were deferred forever. The cause of the slowness: every delivery records
in its own session, so the scope gate rebuilt the organization's software profile and link index
for each one. Now one drain pass shares those reads, a timeout keeps its attempt, the drain reads
the fewest attempts first, and MAX_SLOW_ATTEMPTS dead-letters a delivery slow every time (#4280:
kept, never deleted). No DB.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest

from app.services.ctem.cases import inbox_drain
from app.services.ctem.scoping import gate_reads
from app.services.ctem.scoping import scope_gate_store as gate_store
from app.services.ctem.signals import signal_inbox as inbox


def _rows(attempts: int, count: int = 1) -> list[Any]:
    return [
        SimpleNamespace(
            id=i,
            provider="opencti",
            integration_id="i",
            event_key="create",
            payload={},
            verified=True,
            attempts=attempts,
            created_at=i,
        )
        for i in range(count)
    ]


def _patch(monkeypatch: pytest.MonkeyPatch, rows: list[Any], record: Any) -> dict[str, list[Any]]:
    from app.core import database

    seen: dict[str, list[Any]] = {"deleted": [], "given_back": [], "statements": [], "retried": [], "dead": []}

    class _Session:
        async def __aenter__(self) -> _Session:
            return self

        async def __aexit__(self, *_exc: Any) -> bool:
            return False

        async def execute(self, statement: Any) -> Any:
            seen["statements"].append(statement)
            return SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: rows))

        async def commit(self) -> None:
            return None

    async def delete(row_id: Any) -> None:
        seen["deleted"].append(row_id)

    async def give_back(row_ids: list[Any]) -> None:
        seen["given_back"].extend(row_ids)

    async def retry(row_id: Any, error: str) -> None:
        seen["retried"].append((row_id, error))

    async def dead_letter(row_id: Any, error: str) -> None:
        seen["dead"].append((row_id, error))

    monkeypatch.setattr(database, "async_session", lambda: _Session())
    monkeypatch.setattr(inbox_drain, "record", record)
    # #4280: these deliveries name no listener; the recorded_noop pre-filter is not what this test reads.
    monkeypatch.setattr(inbox, "settles_as_noop", lambda *_a, **_k: False)
    monkeypatch.setattr(inbox, "_delete_many", lambda ids, _one=delete: asyncio.gather(*(_one(i) for i in ids)))
    monkeypatch.setattr(inbox, "_give_back", give_back)
    monkeypatch.setattr(inbox, "_retry", retry)
    monkeypatch.setattr(inbox, "_dead_letter", dead_letter)
    monkeypatch.setattr(inbox, "RECORD_TIMEOUT_SECONDS", 0.02)
    return seen


async def _slow(*_a: Any, **_k: Any) -> bool:
    await asyncio.sleep(10)
    return True


@pytest.mark.asyncio
async def test_a_delivery_slow_every_time_is_dead_lettered_at_the_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    seen = _patch(monkeypatch, _rows(inbox.MAX_SLOW_ATTEMPTS - 1), _slow)
    counts = await inbox_drain.drain(1)
    assert counts["dead_lettered"] == 1 and counts["retried"] == 0
    # #4280: kept with its reason, never deleted.
    assert seen["deleted"] == []
    assert [row_id for row_id, _ in seen["dead"]] == [0] and "over" in seen["dead"][0][1]


@pytest.mark.asyncio
async def test_a_slow_delivery_under_the_cap_keeps_its_attempt(monkeypatch: pytest.MonkeyPatch) -> None:
    seen = _patch(monkeypatch, _rows(2), _slow)
    counts = await inbox_drain.drain(1)
    assert counts["retried"] == 1 and counts["dead_lettered"] == 0
    assert seen["deleted"] == [] and seen["given_back"] == [] and [r for r, _ in seen["retried"]] == [0]


@pytest.mark.asyncio
async def test_the_drain_reads_the_fewest_attempts_first(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fast(*_a: Any, **_k: Any) -> bool:
        return True

    seen = _patch(monkeypatch, _rows(0), fast)
    await inbox_drain.drain(2)
    # #4280: the fresh lane is read first (newest first), then the backlog by attempts, then age.
    selects = [str(s) for s in seen["statements"] if type(s).__name__.lower() == "select"]
    backlog = selects[1].split("ORDER BY", 1)[1]
    assert backlog.index("attempts") < backlog.index("created_at")
    assert "dead_lettered_at IS NULL" in selects[1] and "claimed_until" in selects[1]


@pytest.mark.asyncio
async def test_one_drain_pass_shares_the_gate_reads(monkeypatch: pytest.MonkeyPatch) -> None:
    shared: list[Any] = []

    async def drain(limit: int, *, deadline: float | None = None) -> dict[str, int]:
        shared.append(gate_store._SHARED_READS.get())
        return {"recorded": 0, "retried": 0, "dead_lettered": 0, "coalesced": 0, "deferred": 0}

    async def ready(_deadline: float) -> bool:
        return True

    monkeypatch.setattr(inbox_drain, "drain", drain)
    monkeypatch.setattr(gate_reads, "cached_reads_ready", ready)
    await inbox_drain.drain_within(1.0)
    assert shared and shared[0] is not None
    assert gate_store._SHARED_READS.get() is None


@pytest.mark.asyncio
async def test_a_retried_older_update_never_wins_over_a_newer_one(monkeypatch: pytest.MonkeyPatch) -> None:
    """#4159 review: rows selected by attempts first are recorded oldest first, so coalesce keeps the newest."""
    data = {"id": "indicator--1"}
    older = SimpleNamespace(
        id="old",
        provider="opencti",
        integration_id="i",
        event_key="update",
        payload={"data": data},
        verified=True,
        attempts=3,
        created_at=1,
    )
    newer = SimpleNamespace(
        id="new",
        provider="opencti",
        integration_id="i",
        event_key="update",
        payload={"data": data},
        verified=True,
        attempts=0,
        created_at=2,
    )
    recorded: list[Any] = []

    async def record(_provider: str, _integration_id: str, _event_key: str, payload: Any, **_k: Any) -> bool:
        recorded.append(payload)
        return True

    # The SELECT orders by attempts first: the newer row (0 attempts) comes back before the older (3).
    seen = _patch(monkeypatch, [newer, older], record)
    counts = await inbox_drain.drain(2)
    assert counts["coalesced"] == 1 and counts["recorded"] == 1
    assert seen["deleted"][0] == "old"
    assert recorded == [newer.payload]
