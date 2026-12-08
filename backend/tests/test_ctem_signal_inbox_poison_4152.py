"""A delivery slow to record never holds the signal inbox (#4152).

On ctem.one four OpenCTI create deliveries took over RECORD_TIMEOUT_SECONDS on every pass:
their attempt was given back, the drain read them first again (oldest first), and the 196
deliveries behind them were deferred forever. The cause of the slowness: every delivery records
in its own session, so the scope gate rebuilt the organization's software profile and link index
for each one. Now one drain pass shares those reads, a timeout keeps its attempt, the drain reads
the fewest attempts first, and MAX_SLOW_ATTEMPTS drops a delivery slow every time. No DB.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest

from app.services import ctem_scope_gate_store as gate_store
from app.services import ctem_signal_inbox as inbox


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

    seen: dict[str, list[Any]] = {"deleted": [], "given_back": [], "statements": []}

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

    monkeypatch.setattr(database, "async_session", lambda: _Session())
    monkeypatch.setattr(inbox, "record", record)
    monkeypatch.setattr(inbox, "_delete", delete)
    monkeypatch.setattr(inbox, "_give_back", give_back)
    monkeypatch.setattr(inbox, "RECORD_TIMEOUT_SECONDS", 0.02)
    return seen


async def _slow(*_a: Any, **_k: Any) -> bool:
    await asyncio.sleep(10)
    return True


@pytest.mark.asyncio
async def test_a_delivery_slow_every_time_is_dropped_at_the_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    seen = _patch(monkeypatch, _rows(inbox.MAX_SLOW_ATTEMPTS - 1), _slow)
    counts = await inbox.drain(1)
    assert counts["dropped"] == 1 and counts["retried"] == 0
    assert seen["deleted"] == [0]


@pytest.mark.asyncio
async def test_a_slow_delivery_under_the_cap_keeps_its_attempt(monkeypatch: pytest.MonkeyPatch) -> None:
    seen = _patch(monkeypatch, _rows(2), _slow)
    counts = await inbox.drain(1)
    assert counts["retried"] == 1 and counts["dropped"] == 0
    assert seen["deleted"] == [] and seen["given_back"] == []


@pytest.mark.asyncio
async def test_the_drain_reads_the_fewest_attempts_first(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fast(*_a: Any, **_k: Any) -> bool:
        return True

    seen = _patch(monkeypatch, _rows(0), fast)
    await inbox.drain(1)
    select = str(seen["statements"][0])
    order = select.split("ORDER BY", 1)[1]
    assert order.index("attempts") < order.index("created_at")


@pytest.mark.asyncio
async def test_one_drain_pass_shares_the_gate_reads(monkeypatch: pytest.MonkeyPatch) -> None:
    shared: list[Any] = []

    async def drain(limit: int, *, deadline: float | None = None) -> dict[str, int]:
        shared.append(gate_store._SHARED_READS.get())
        return {"recorded": 0, "retried": 0, "dropped": 0, "coalesced": 0, "deferred": 0}

    async def ready(_deadline: float) -> bool:
        return True

    monkeypatch.setattr(inbox, "drain", drain)
    monkeypatch.setattr(inbox, "_gate_reads_ready", ready)
    await inbox.drain_within(1.0)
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
    counts = await inbox.drain(2)
    assert counts["coalesced"] == 1 and counts["recorded"] == 1
    assert seen["deleted"][0] == "old"
    assert recorded == [newer.payload]
