"""#4206: a source or held recheck stopped by the round cap says so and stays owed until drained."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy.dialects import postgresql

from app.services.ctem.scoping import scope_gate_store as store
from app.services.inventory import sync as osync


class _Savepoint:
    def __init__(self, log: list[str]) -> None:
        self._log = log

    async def __aenter__(self) -> None:
        return None

    async def __aexit__(self, exc_type: Any, *_: Any) -> bool:
        self._log.append("rolled back" if exc_type else "committed")
        return False


class _SavepointDb:
    def __init__(self) -> None:
        self.savepoints: list[str] = []

    async def flush(self) -> None:
        return None

    def begin_nested(self) -> _Savepoint:
        return _Savepoint(self.savepoints)


class _Backlog:
    """A source's pending signals: each batch decides the oldest *batch* of them; the count reads the rest."""

    def __init__(self, size: int) -> None:
        self.left = size
        self.counted = 0

    async def recheck(self, _db: Any, *, organization_id: Any, source: str, since: Any, batch: int) -> dict[str, int]:
        decided = min(batch, self.left)
        self.left -= decided
        return {"to_validate": decided} if decided else {}

    async def count(self, _db: Any, *, organization_id: Any, source: str, since: Any) -> int:
        self.counted += 1
        return self.left


def _patch(monkeypatch: pytest.MonkeyPatch, backlog: _Backlog) -> None:
    from app.services import organizations

    async def get_primary(_db: Any) -> Any:
        return SimpleNamespace(id=uuid.uuid4())

    monkeypatch.setattr(organizations, "get_primary", get_primary)
    monkeypatch.setattr(store, "recheck_source_unmatched", backlog.recheck)
    monkeypatch.setattr(store, "count_source_unmatched", backlog.count)


async def _assets_run(previous: dict[str, Any], *, rows_written: int) -> dict[str, Any]:
    """The source recheck part of one inbound assets run, as run_sync writes it."""
    result: dict[str, Any] = {"rows_written": rows_written, "added": rows_written}
    if osync.source_recheck_due(result, previous):
        osync.record_source_recheck(result, await osync._recheck_source_unmatched(_SavepointDb(), "github"))  # type: ignore[arg-type]
    return result


@pytest.mark.asyncio
async def test_a_backlog_over_the_cap_is_drained_by_the_following_runs(monkeypatch: pytest.MonkeyPatch) -> None:
    cap = osync.RECHECK_SYNC_BATCH * osync.RECHECK_MAX_ROUNDS
    assert cap == 5000
    backlog = _Backlog(5045)
    _patch(monkeypatch, backlog)

    first = await _assets_run({}, rows_written=3)
    rechecked = first["ctem_source_rechecked"]
    assert rechecked == {"to_validate": 5000, "truncated": True, "remaining": 45}
    assert first["source_recheck_pending"] is True
    # #5083: the inventory's own fields never carry the recheck backlog.
    assert "recheck_truncated" not in first and "recheck_remaining" not in first and "warning" not in first

    # Run 2 writes nothing: still due through rows_written, it decides the 45 and ends short.
    second = await _assets_run(first, rows_written=0)
    assert second["ctem_source_rechecked"] == {"to_validate": 45}
    assert "source_recheck_pending" not in second and "recheck_truncated" not in second

    # Run 3 writes nothing either: nothing is owed any more.
    assert not osync.source_recheck_due({"rows_written": 0}, second)
    assert backlog.left == 0 and backlog.counted == 1


@pytest.mark.asyncio
async def test_a_capped_run_followed_by_quiet_runs_keeps_draining(monkeypatch: pytest.MonkeyPatch) -> None:
    """The defect: a third run after the cap was not due; pending keeps every run due until one ends short."""
    backlog = _Backlog(12_000)
    _patch(monkeypatch, backlog)
    first = await _assets_run({}, rows_written=1)
    second = await _assets_run(first, rows_written=0)
    assert second["source_recheck_pending"] is True
    assert second["ctem_source_rechecked"]["remaining"] == 2000
    third = await _assets_run(second, rows_written=0)
    assert third["ctem_source_rechecked"] == {"to_validate": 2000}
    assert "source_recheck_pending" not in third
    assert backlog.left == 0


@pytest.mark.asyncio
async def test_a_run_under_the_cap_is_unchanged(monkeypatch: pytest.MonkeyPatch) -> None:
    backlog = _Backlog(250)
    _patch(monkeypatch, backlog)
    result = await _assets_run({}, rows_written=2)
    assert result["ctem_source_rechecked"] == {"to_validate": 250}
    assert "source_recheck_pending" not in result and "recheck_truncated" not in result
    assert backlog.counted == 0  # no count when the run ended short


@pytest.mark.asyncio
async def test_a_backlog_of_exactly_the_cap_is_not_truncated(monkeypatch: pytest.MonkeyPatch) -> None:
    backlog = _Backlog(5000)
    _patch(monkeypatch, backlog)
    result = await _assets_run({}, rows_written=2)
    assert result["ctem_source_rechecked"] == {"to_validate": 5000}
    assert "source_recheck_pending" not in result
    assert backlog.counted == 1


@pytest.mark.asyncio
async def test_a_failed_count_still_says_truncated(monkeypatch: pytest.MonkeyPatch) -> None:
    backlog = _Backlog(6000)
    _patch(monkeypatch, backlog)

    async def count(*_: Any, **__: Any) -> int:
        raise RuntimeError("canceling statement due to statement timeout")

    monkeypatch.setattr(store, "count_source_unmatched", count)
    result = await _assets_run({}, rows_written=2)
    assert result["ctem_source_rechecked"] == {"to_validate": 5000, "truncated": True}
    assert result["source_recheck_pending"] is True
    assert "recheck_truncated" not in result and "recheck_remaining" not in result


@pytest.mark.asyncio
async def test_the_held_recheck_says_truncated_too(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services import organizations

    left = {"n": 5100}

    async def get_primary(_db: Any) -> Any:
        return SimpleNamespace(id=uuid.uuid4())

    async def prefetch(*_: Any, **__: Any) -> None:
        return None

    async def recheck(
        _db: Any, *, organization_id: Any, since: Any, batch: int, prefetched: bool, open_budget: Any = None
    ) -> dict[str, int]:
        decided = min(batch, left["n"])
        left["n"] -= decided
        return {"case": decided} if decided else {}

    async def count(_db: Any, *, organization_id: Any, since: Any) -> int:
        return left["n"]

    monkeypatch.setattr(organizations, "get_primary", get_primary)
    monkeypatch.setattr(store, "prefetch_held", prefetch)
    monkeypatch.setattr(store, "recheck_held", recheck)
    monkeypatch.setattr(store, "count_held", count)
    counts = await osync._recheck_held_signals(_SavepointDb())  # type: ignore[arg-type]
    assert counts == {"case": 5000, "truncated": True, "remaining": 100}
    assert osync.recheck_truncated(counts)
    assert osync.recheck_warning(counts) is None  # a cut is not a failure: it is owed, not warned as an error
    again = await osync._recheck_held_signals(_SavepointDb())  # type: ignore[arg-type]
    assert again == {"case": 100}
    assert not osync.recheck_truncated(again)


def test_a_failed_run_keeps_the_held_recheck_owed() -> None:
    result: dict[str, Any] = {"error": "provider down"}
    osync.keep_source_recheck_owed("primary_assets", result, {"held_recheck_pending": True})
    assert result["held_recheck_pending"] is True
    quiet: dict[str, Any] = {"error": "provider down"}
    osync.keep_source_recheck_owed("primary_assets", quiet, {})
    assert "held_recheck_pending" not in quiet


def test_the_counts_use_the_selection_filters() -> None:
    """The count and the batch share one filter, so ``remaining`` counts what the next run selects."""
    org, since = uuid.uuid4(), datetime.now(UTC)
    source_sql = " ".join(
        str(c.compile(dialect=postgresql.dialect())) for c in store._source_unmatched_filter(org, "github", since)
    )
    for column in ("organization_id", "source_provider", "state", "updated_at", "decision"):
        assert f"ctem_signals.{column}" in source_sql
    held_sql = " ".join(str(c.compile(dialect=postgresql.dialect())) for c in store._held_filter(org, since))
    for column in ("organization_id", "state", "updated_at", "decision"):
        assert f"ctem_signals.{column}" in held_sql
    assert "source_provider" not in held_sql
