"""#4329: an organization sync cut by a worker shutdown is retried, never recorded as a failed run.

A rolling deploy cancels the in-flight sync; the cancellation closes its database connection inside
the recheck's savepoint (``ROLLBACK TO SAVEPOINT`` then fails on a closed connection). The run must
end there, roll back, record ``interrupted`` and retry within the first retry delay, with the Redis
lock released; a live run keeps its lock however long it lasts; an ordinary failure keeps today's
behaviour. Pure checks: the database, Redis, the import and the recheck are stubbed.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import asyncpg  # type: ignore[import-untyped]
import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.exc import InterfaceError, PendingRollbackError, ResourceClosedError

from app.models.organization_profile import OrganizationContextSync
from app.services.inventory import sync as osync

NOW = datetime(2026, 12, 8, 15, 21, tzinfo=UTC)


class _Redis:
    """SET NX EX, EXPIRE, TTL and DELETE with real expiry, the calls the run lock makes."""

    def __init__(self) -> None:
        self.until: dict[str, float] = {}
        self.refreshes = 0

    def _alive(self, key: str) -> bool:
        return self.until.get(key, 0.0) > time.monotonic()

    async def set(self, key: str, _value: str, *, nx: bool = False, ex: float = 0) -> bool:
        if nx and self._alive(key):
            return False
        self.until[key] = time.monotonic() + ex
        return True

    async def expire(self, key: str, seconds: float) -> bool:
        if not self._alive(key):
            return False
        self.refreshes += 1
        self.until[key] = time.monotonic() + seconds
        return True

    async def ttl(self, key: str) -> int:
        return int(self.until[key] - time.monotonic()) if self._alive(key) else -2

    async def delete(self, key: str) -> None:
        self.until.pop(key, None)


@pytest.fixture
def redis(monkeypatch: pytest.MonkeyPatch) -> _Redis:
    from app.core import redis as redis_module

    fake = _Redis()

    async def client() -> _Redis:
        return fake

    monkeypatch.setattr(redis_module, "redis_client", client)
    return fake


def _sync(**kwargs: Any) -> SimpleNamespace:
    base = {
        "id": uuid.uuid4(),
        "section": "assets",
        "source": "github",
        "direction": "inbound",
        "frequency": "daily",
        "hour": 5,
        "minute": 0,
        "weekday": 0,
        "timezone": "UTC",
        "enabled": True,
        "paused_reason": "",
        "owner_user_id": uuid.uuid4(),
        "filters": {},
        "batch_type": None,
        "remove_gone": False,
        "excluded_external_ids": [],
        "last_result": None,
        "last_run_at": None,
        "next_run_at": NOW,
    }
    base.update(kwargs)
    return SimpleNamespace(**base)


class _Nested:
    async def __aenter__(self) -> None:
        return None

    async def __aexit__(self, *_exc: Any) -> bool:
        return False


class _Db:
    """One session: asset rows written by the run stay pending until a commit, dropped by a rollback."""

    is_active = True

    def __init__(self, sync: SimpleNamespace) -> None:
        self.sync = sync
        self.owner = SimpleNamespace(id=uuid.uuid4(), email="admin@example.com", is_active=True, is_admin=True)
        self.pending: list[int] = []
        self.committed: list[int] = []
        self.calls: list[str] = []

    async def execute(self, _query: Any) -> Any:
        due = [self.sync.id] if self.sync.next_run_at and self.sync.next_run_at <= NOW else []
        return SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: due))

    async def get(self, model: Any, _id: Any) -> Any:
        return self.sync if model is OrganizationContextSync else self.owner

    async def flush(self) -> None:
        return None

    def begin_nested(self) -> _Nested:
        return _Nested()

    async def commit(self) -> None:
        self.calls.append("commit")
        self.committed.extend(self.pending)
        self.pending.clear()

    async def rollback(self) -> None:
        self.calls.append("rollback")
        self.pending.clear()


def _plan() -> SimpleNamespace:
    return SimpleNamespace(
        new=[1, 2, 3],
        updated=[],
        gone=[],
        gone_kept=[],
        newly_missing=0,
        remove_gone=False,
        excluded_removed=[],
        superseded=[],
        excluded=[],
        error=None,
        on_records=True,
        has_writes=True,
        profile=None,
        software=None,
        software_rows=None,
        software_error=None,
        software_unread=[],
    )


@pytest.fixture
def run_stubs(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """An inbound GitHub assets run: the import writes three rows, then the source recheck runs."""
    from app.services import audit, ctem_scope_gate_store, organizations
    from app.services.inventory import platform_import as imp

    state: dict[str, Any] = {"audit": [], "recheck_error": None, "preview_delay": 0.0}

    async def preview_import(db: _Db, **_kw: Any) -> tuple[SimpleNamespace, None]:
        if state["preview_delay"]:
            await asyncio.sleep(state["preview_delay"])
        return _plan(), None

    async def apply_record_import(db: _Db, plan: Any, *, actor: str) -> int:
        db.pending.extend([1, 2, 3])
        return 3

    async def get_primary(_db: Any) -> Any:
        return SimpleNamespace(id=uuid.uuid4())

    async def recheck_source_unmatched(_db: Any, **_kw: Any) -> dict[str, int]:
        if state["recheck_error"] is not None:
            raise state["recheck_error"]
        return {"to_validate": 0}

    async def log_audit(_db: Any, **kwargs: Any) -> None:
        state["audit"].append(kwargs)

    monkeypatch.setattr(imp, "preview_import", preview_import)
    monkeypatch.setattr(imp, "apply_record_import", apply_record_import)
    monkeypatch.setattr(organizations, "get_primary", get_primary)
    monkeypatch.setattr(ctem_scope_gate_store, "recheck_source_unmatched", recheck_source_unmatched)
    monkeypatch.setattr(audit, "log_audit", log_audit)
    return state


def _lock_key(sync: SimpleNamespace) -> str:
    return f"copilot:org_context_sync:{sync.id}"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "cut",
    [
        pytest.param(asyncio.CancelledError(), id="cancellation-inside-begin-nested"),
        pytest.param(
            InterfaceError("ROLLBACK TO SAVEPOINT", None, Exception("connection is closed")),
            id="closed-connection-inside-begin-nested",
        ),
    ],
)
async def test_a_sync_cut_inside_the_recheck_savepoint_keeps_its_inventory_and_owes_the_recheck(
    run_stubs: dict[str, Any], redis: _Redis, cut: BaseException
) -> None:
    sync = _sync()
    db = _Db(sync)
    run_stubs["recheck_error"] = cut
    if isinstance(cut, asyncio.CancelledError):
        # The worker's shutdown goes on once the retry is recorded.
        with pytest.raises(asyncio.CancelledError):
            await osync.run_due_syncs(db, now=NOW)
    else:
        assert await osync.run_due_syncs(db, now=NOW) == 0
    result = sync.last_result
    # #6358 (reverses #4329's whole rollback): the inventory was committed at its checkpoint, before the
    # recheck; only the recheck was cut, and it stays owed to the next run. No error, no retry.
    assert result["recheck_interrupted_at"] and result["source_recheck_pending"] is True
    assert not result.get("error") and "retry_attempt" not in result and not result.get("interrupted")
    assert sync.next_run_at == osync.next_run(sync, NOW)
    assert db.committed == [1, 2, 3] and db.calls == ["commit", "rollback", "commit"]
    # #6358: the run's audit entry was flushed on the live session before the checkpoint committed it with
    # the inventory (one entry, never one on the dead session), and the lock is free for the retry.
    assert len(run_stubs["audit"]) == 1 and run_stubs["audit"][0]["details"]["rows_written"] == 3
    assert _lock_key(sync) not in redis.until
    # The run's own times, never the tick's alone.
    assert result["started_at"] and result["ended_at"] >= result["started_at"]
    assert sync.last_run_at >= datetime.fromisoformat(result["started_at"])


@pytest.mark.asyncio
async def test_a_run_longer_than_its_lock_keeps_it_and_a_second_run_is_skipped(
    monkeypatch: pytest.MonkeyPatch, run_stubs: dict[str, Any], redis: _Redis
) -> None:
    monkeypatch.setattr(osync, "LOCK_SECONDS", 0.2)
    monkeypatch.setattr(osync, "LOCK_REFRESH_SECONDS", 0.05)
    run_stubs["preview_delay"] = 0.6  # three times the lock's life
    sync = _sync()
    db = _Db(sync)
    first = asyncio.create_task(osync.run_sync(db, sync, trigger="schedule"))
    await asyncio.sleep(0.45)  # past the lock's life without a refresh
    second = await osync.run_sync(_Db(sync), sync, trigger="schedule")
    assert second.get("skipped")
    outcome = await first
    assert outcome["rows_written"] == 3 and outcome["error"] is None
    assert redis.refreshes >= 3
    assert _lock_key(sync) not in redis.until  # released at the end, the refresh stopped with the run
    await asyncio.sleep(0.1)
    assert _lock_key(sync) not in redis.until


@pytest.mark.asyncio
async def test_a_tick_that_finds_the_lock_held_tries_again_soon_and_keeps_the_last_result(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    last = {"added": 4, "updated": 0, "removed": 0, "version": None, "error": None}
    sync = _sync(last_result=dict(last))
    db = _Db(sync)

    async def run_now(_db: Any, _row: Any, *, trigger: str) -> dict[str, Any]:
        return {"added": 0, "updated": 0, "removed": 0, "version": None, "error": None, "skipped": "busy"}

    monkeypatch.setattr(osync, "run_now", run_now)
    assert await osync.run_due_syncs(db, now=NOW) == 0
    assert sync.next_run_at == NOW + osync.RETRY_DELAYS[0]
    assert sync.last_result == last and sync.last_run_at is None


@pytest.mark.asyncio
async def test_an_ordinary_failure_keeps_todays_behaviour(monkeypatch: pytest.MonkeyPatch) -> None:
    sync = _sync()
    db = _Db(sync)

    async def run_now(_db: Any, _row: Any, *, trigger: str) -> dict[str, Any]:
        raise ValueError("section must be one of assets, software")

    monkeypatch.setattr(osync, "run_now", run_now)
    assert await osync.run_due_syncs(db, now=NOW) == 0
    result = sync.last_result
    assert result["error"].startswith("ValueError: ") and "section must be one of" in result["error"]
    assert result["transient"] is False and "interrupted" not in result and "retry_at" not in result
    assert sync.next_run_at == osync.next_run(sync, NOW)


@pytest.mark.parametrize(
    "error",
    [
        asyncio.CancelledError(),
        PendingRollbackError(
            "This Session's transaction has been rolled back due to a previous exception during flush."
        ),
        InterfaceError("ROLLBACK TO SAVEPOINT", None, Exception("connection is closed")),
        PendingRollbackError("Can't reconnect until invalid transaction is rolled back."),
        ResourceClosedError("This Connection is closed"),
        asyncpg.InterfaceError("connection is closed"),
        asyncpg.ConnectionDoesNotExistError("connection was closed in the middle of operation"),
    ],
)
def test_a_cut_connection_or_a_cancellation_is_an_interruption(error: BaseException) -> None:
    assert osync.is_interrupted(error) and osync.is_transient(error)


def test_what_sqlalchemy_raises_on_a_cut_connection_is_an_interruption_by_its_type() -> None:
    engine = create_engine("sqlite://")
    closed = engine.connect()
    closed.close()
    with pytest.raises(ResourceClosedError) as on_closed:
        closed.execute(text("SELECT 1"))
    with engine.connect() as cut:
        cut.begin()
        cut.invalidate()
        with pytest.raises(PendingRollbackError) as on_cut:
            cut.execute(text("SELECT 1"))
    assert osync.is_interrupted(on_closed.value) and osync.is_interrupted(on_cut.value)


def test_an_interruption_recorded_by_an_earlier_build_is_retried() -> None:
    assert osync.is_transient("PendingRollbackError: This Session's transaction has been rolled back")
    assert osync.is_transient(osync.INTERRUPTED_ERROR)


@pytest.mark.parametrize(
    "error",
    [
        ValueError("section must be one of"),
        RuntimeError("canceling statement due to statement timeout"),
        # A source's own words are no cut of ours: the type says who raised.
        ValueError("the agent's connection is closed"),
    ],
)
def test_a_refusal_or_a_statement_timeout_is_no_interruption(error: BaseException) -> None:
    # A statement timeout leaves the connection usable: the recheck halves its batch (#2629).
    assert not osync.is_interrupted(error)


def test_the_lock_refresh_beats_well_inside_the_lock_life() -> None:
    assert osync.LOCK_REFRESH_SECONDS * 3 <= osync.LOCK_SECONDS


@pytest.mark.asyncio
async def test_a_recheck_cut_by_a_closed_connection_ends_the_run(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services import ctem_scope_gate_store, organizations

    async def get_primary(_db: Any) -> Any:
        return SimpleNamespace(id=uuid.uuid4())

    async def recheck(_db: Any, **_kw: Any) -> dict[str, int]:
        raise InterfaceError("ROLLBACK TO SAVEPOINT", None, Exception("connection is closed"))

    monkeypatch.setattr(organizations, "get_primary", get_primary)
    monkeypatch.setattr(ctem_scope_gate_store, "recheck_source_unmatched", recheck)
    with pytest.raises(InterfaceError):
        await osync._recheck_source_unmatched(_Db(_sync()), "github")


@pytest.mark.asyncio
async def test_a_recheck_statement_timeout_still_halves_the_batch(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services import ctem_scope_gate_store, organizations

    batches: list[int] = []

    async def get_primary(_db: Any) -> Any:
        return SimpleNamespace(id=uuid.uuid4())

    async def recheck(_db: Any, *, batch: int, **_kw: Any) -> dict[str, int]:
        batches.append(batch)
        if batch > 25:
            raise RuntimeError("canceling statement due to statement timeout")
        return {"to_validate": 1}

    monkeypatch.setattr(organizations, "get_primary", get_primary)
    monkeypatch.setattr(ctem_scope_gate_store, "recheck_source_unmatched", recheck)
    monkeypatch.setattr("app.core.utils.is_statement_timeout", lambda exc: "statement timeout" in str(exc))
    counts = await osync._recheck_source_unmatched(_Db(_sync()), "github")
    assert batches == [100, 50, 25] and counts == {"to_validate": 1}


def test_retry_delays_bring_an_interrupted_run_back_within_the_hour() -> None:
    sync = _sync()
    result = {"error": osync.INTERRUPTED_ERROR, "transient": True, "interrupted": True}
    at = osync.schedule_after(sync, result, prior_attempts=0, now=NOW)
    assert at - NOW == timedelta(minutes=5)
