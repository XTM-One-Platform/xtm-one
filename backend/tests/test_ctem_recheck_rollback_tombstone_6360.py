# SPDX-License-Identifier: Apache-2.0

"""#6360: a sync recheck never decides again a rollback-retracted signal, and the held recheck caps its openings."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy.dialects import postgresql

from app.services.ctem.scoping import parked_recheck
from app.services.ctem.scoping import scope_gate_store as store
from app.services.ctem.signals import signals as ctem_signals
from app.services.ctem.signals.rollback import ROLLBACK_REASON_CODE, ROLLED_BACK_EVIDENCE
from app.services.inventory import sync as osync

_ORG = uuid.uuid4()
_SINCE = datetime(2026, 12, 20, tzinfo=UTC)


def _sql(clauses: Any) -> str:
    dialect = postgresql.dialect()  # type: ignore[no-untyped-call]
    return " ".join(str(c.compile(dialect=dialect, compile_kwargs={"literal_binds": True})) for c in clauses)


def test_the_tombstone_key_is_the_one_the_rollback_writes() -> None:
    # rollback_provider_added_pass writes evidence["rolled_back"] = ROLLBACK_REASON_CODE on each retracted signal.
    assert ROLLED_BACK_EVIDENCE == "rolled_back"
    assert ROLLBACK_REASON_CODE == "provider_added_pass"


@pytest.mark.parametrize(
    "clauses",
    [
        store._held_filter(_ORG, _SINCE),
        store._source_unmatched_filter(_ORG, "github", _SINCE),
        store._version_unverified_filter(_ORG, _SINCE, unresolved=True, exclude_source="intune"),
    ],
    ids=["held", "source_unmatched", "version_unverified_and_6335_unresolved"],
)
def test_every_sync_recheck_selection_leaves_out_the_retracted_signals(clauses: Any) -> None:
    sql = _sql(clauses)
    assert "rolled_back" in sql and "IS NULL" in sql


@pytest.mark.asyncio
async def test_recheck_parked_leaves_out_the_retracted_signals() -> None:
    seen: list[Any] = []

    class _Result:
        def scalars(self) -> list[Any]:
            return []

    class _Db:
        async def execute(self, statement: Any) -> _Result:
            seen.append(statement)
            return _Result()

    assert await parked_recheck.recheck_parked(_Db(), batch=5) == {}  # type: ignore[arg-type]
    dialect = postgresql.dialect()  # type: ignore[no-untyped-call]
    sql = str(seen[0].compile(dialect=dialect, compile_kwargs={"literal_binds": True}))
    assert "rolled_back" in sql


def test_a_new_sighting_lifts_the_tombstone() -> None:
    """Only a new sighting decides a retracted signal again: its evidence starts from the incoming sighting."""
    stored = {"rolled_back": ROLLBACK_REASON_CODE, "host": "a.example.com"}
    merged = ctem_signals.merge_evidence(stored, {"host": "a.example.com", "port": 443})
    assert "rolled_back" not in merged


class _Row(SimpleNamespace):
    pass


def _rows(n: int) -> list[Any]:
    return [_Row(id=i, state="watchlist") for i in range(n)]


def _stub_held(monkeypatch: pytest.MonkeyPatch, rows: list[Any], verdict: Any) -> list[int]:
    chunks: list[int] = []

    async def held(_db: Any, **_kw: Any) -> list[Any]:
        return rows

    async def decide_again(_db: Any, picked: list[Any], *, now: Any = None, prefetched: bool = False) -> dict[str, int]:
        chunks.append(len(picked))
        counts: dict[str, int] = {}
        for row in picked:
            row.state = verdict(row)
            counts[row.state] = counts.get(row.state, 0) + 1
        return counts

    monkeypatch.setattr(store, "_held_for_recheck", held)
    monkeypatch.setattr(store, "_decide_again", decide_again)
    return chunks


@pytest.mark.asyncio
async def test_the_held_recheck_never_confirms_past_its_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    rows = _rows(100)
    chunks = _stub_held(monkeypatch, rows, lambda _row: "confirmed")
    counts = await store.recheck_held(object(), organization_id=_ORG, since=_SINCE, batch=100, open_budget=10)  # type: ignore[arg-type]
    assert counts == {"confirmed": 10, "capped": 90}
    assert chunks == [10]
    # The rows not reached keep their state: they stay held for the next sync.
    assert sum(1 for row in rows if row.state == "watchlist") == 90


@pytest.mark.asyncio
async def test_rows_that_stay_held_do_not_use_the_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    rows = _rows(30)
    # Every third row is confirmed, the rest stay on the watchlist.
    _stub_held(monkeypatch, rows, lambda row: "confirmed" if row.id % 3 == 0 else "watchlist")
    counts = await store.recheck_held(object(), organization_id=_ORG, since=_SINCE, batch=30, open_budget=4)  # type: ignore[arg-type]
    assert store.openings(counts) == 4
    assert counts["watchlist"] + counts["confirmed"] + counts.get("capped", 0) == 30


@pytest.mark.asyncio
async def test_no_budget_keeps_the_old_behaviour(monkeypatch: pytest.MonkeyPatch) -> None:
    rows = _rows(20)
    chunks = _stub_held(monkeypatch, rows, lambda _row: "confirmed")
    counts = await store.recheck_held(object(), organization_id=_ORG, since=_SINCE, batch=20)  # type: ignore[arg-type]
    assert counts == {"confirmed": 20} and chunks == [20]


def test_the_cap_reads_its_setting(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CTEM_RECHECK_HELD_OPEN_CAP", raising=False)
    assert store.held_open_cap() == store.HELD_OPEN_CAP_DEFAULT
    monkeypatch.setenv("CTEM_RECHECK_HELD_OPEN_CAP", "0")
    assert store.held_open_cap() == 0
    monkeypatch.setenv("CTEM_RECHECK_HELD_OPEN_CAP", "many")
    assert store.held_open_cap() == store.HELD_OPEN_CAP_DEFAULT


class _Nested:
    async def __aenter__(self) -> None:
        return None

    async def __aexit__(self, *_exc: Any) -> bool:
        return False


class _Db:
    async def flush(self) -> None:
        return None

    def begin_nested(self) -> _Nested:
        return _Nested()


def _stub_sync(monkeypatch: pytest.MonkeyPatch, backlog: dict[str, int]) -> list[Any]:
    from app.services import organizations

    budgets: list[Any] = []

    async def get_primary(_db: Any) -> Any:
        return SimpleNamespace(id=_ORG)

    async def prefetch(*_: Any, **__: Any) -> None:
        return None

    async def recheck(
        _db: Any, *, organization_id: Any, since: Any, batch: int, prefetched: bool, open_budget: Any = None
    ) -> dict[str, int]:
        # Every held signal is confirmed (the 6 Dec wave): the budget alone bounds the pass.
        budgets.append(open_budget)
        take = min(batch, backlog["n"], open_budget if open_budget is not None else batch)
        backlog["n"] -= take
        counts = {"confirmed": take} if take else {}
        if open_budget is not None and take == open_budget and backlog["n"]:
            counts["capped"] = min(batch, backlog["n"] + take) - take
        return counts

    async def count(_db: Any, *, organization_id: Any, since: Any) -> int:
        return backlog["n"]

    monkeypatch.setattr(organizations, "get_primary", get_primary)
    monkeypatch.setattr(store, "prefetch_held", prefetch)
    monkeypatch.setattr(store, "recheck_held", recheck)
    monkeypatch.setattr(store, "count_held", count)
    return budgets


@pytest.mark.asyncio
async def test_one_sync_confirms_at_most_the_cap_and_stays_owed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CTEM_RECHECK_HELD_OPEN_CAP", "50")
    backlog = {"n": 330}
    budgets = _stub_sync(monkeypatch, backlog)
    counts = await osync._recheck_held_signals(_Db())  # type: ignore[arg-type]
    assert counts["confirmed"] == 50
    assert counts["open_cap"] == 50 and counts["truncated"] is True and counts["remaining"] == 280
    assert osync.recheck_truncated(counts) and osync.recheck_warning(counts) is None
    assert budgets == [50]
    again = await osync._recheck_held_signals(_Db())  # type: ignore[arg-type]
    assert again["confirmed"] == 50 and again["remaining"] == 230


@pytest.mark.asyncio
async def test_a_backlog_under_the_cap_ends_short_and_is_not_owed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CTEM_RECHECK_HELD_OPEN_CAP", "50")
    budgets = _stub_sync(monkeypatch, {"n": 12})
    counts = await osync._recheck_held_signals(_Db())  # type: ignore[arg-type]
    assert counts == {"confirmed": 12}
    assert budgets == [50]


@pytest.mark.asyncio
async def test_a_zero_cap_passes_no_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CTEM_RECHECK_HELD_OPEN_CAP", "0")
    budgets = _stub_sync(monkeypatch, {"n": 120})
    counts = await osync._recheck_held_signals(_Db())  # type: ignore[arg-type]
    assert counts == {"confirmed": 120}
    assert budgets == [None, None]
