"""#6358: an inventory sync commits its inventory before its signal side, never inherits a spent retry
budget or a stale queue flag, and a sync left days without a finished run is queued again.

Pure checks: the database, Redis, the import and the recheck are stubbed (the harness of #4329).
"""

from __future__ import annotations

import asyncio
import time
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any, cast

import pytest

from app.core.failures import FailureKind, FailureText
from app.models.organization_profile import OrganizationContextSync
from app.services.inventory import sync as osync

NOW = datetime(2026, 12, 20, 9, 14, tzinfo=UTC)


class _Redis:
    def __init__(self) -> None:
        self.until: dict[str, float] = {}

    def _alive(self, key: str) -> bool:
        return self.until.get(key, 0.0) > time.monotonic()

    async def set(self, key: str, _value: str, *, nx: bool = False, ex: float = 0) -> bool:
        if nx and self._alive(key):
            return False
        self.until[key] = time.monotonic() + ex
        return True

    async def expire(self, key: str, seconds: float) -> bool:
        self.until[key] = time.monotonic() + seconds
        return True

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
        "source": "defender",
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
        "created_at": NOW,
    }
    base.update(kwargs)
    return SimpleNamespace(**base)


class _Nested:
    async def __aenter__(self) -> None:
        return None

    async def __aexit__(self, *_exc: Any) -> bool:
        return False


class _Db:
    """One session: rows stay pending until a commit, dropped by a rollback; the sync row is snapshotted."""

    is_active = True

    def __init__(self, sync: SimpleNamespace, *, overdue_rows: list[SimpleNamespace] | None = None) -> None:
        self.sync = sync
        self.owner = SimpleNamespace(id=uuid.uuid4(), email="admin@example.com", is_active=True, is_admin=True)
        self.pending: list[int] = []
        self.committed: list[int] = []
        self.calls: list[str] = []
        self.overdue_rows = overdue_rows
        self.saved_row: dict[str, Any] = {"last_result": sync.last_result, "last_run_at": sync.last_run_at}

    async def execute(self, _query: Any) -> Any:
        rows = self.overdue_rows if self.overdue_rows is not None else [self.sync]
        due = [self.sync.id] if self.sync.next_run_at and self.sync.next_run_at <= NOW else []
        return SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: rows if _is_full(_query) else due))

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
        self.saved_row = {"last_result": self.sync.last_result, "last_run_at": self.sync.last_run_at}

    async def rollback(self) -> None:
        self.calls.append("rollback")
        self.pending.clear()
        # A rollback reloads the row as last committed.
        self.sync.last_result = self.saved_row["last_result"]
        self.sync.last_run_at = self.saved_row["last_run_at"]


def _is_full(query: Any) -> bool:
    """Whether *query* selects whole sync rows (the overdue read), not their ids (the due read)."""
    return "organization_context_syncs.id," in str(query)


def _plan() -> SimpleNamespace:
    return SimpleNamespace(
        new=[1, 2, 3],
        updated=[],
        gone=[],
        gone_kept=[],
        newly_missing=0,
        still_unseen=[],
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
    """An inbound assets run that adds three rows, so its source recheck is due."""
    from app.services import audit, organizations
    from app.services.ctem.scoping import scope_gate_store as ctem_scope_gate_store
    from app.services.inventory import platform_import as imp

    state: dict[str, Any] = {"recheck": None, "rounds": 0, "audits": 0}

    async def preview_import(db: _Db, **_kw: Any) -> tuple[SimpleNamespace, None]:
        return _plan(), None

    async def apply_record_import(db: _Db, plan: Any, *, actor: str) -> int:
        db.pending.extend([1, 2, 3])
        return 3

    async def get_primary(_db: Any) -> Any:
        return SimpleNamespace(id=uuid.uuid4())

    async def recheck_source_unmatched(_db: Any, *, batch: int, **_kw: Any) -> dict[str, int]:
        state["rounds"] += 1
        if state["recheck"] is not None:
            return cast(dict[str, int], await state["recheck"](batch))
        return {"to_validate": 0}

    async def count_source_unmatched(_db: Any, **_kw: Any) -> int:
        return 7

    async def log_audit(db: _Db, **_kw: Any) -> None:
        state["audits"] += 1
        db.calls.append("audit")

    monkeypatch.setattr(imp, "preview_import", preview_import)
    monkeypatch.setattr(imp, "apply_record_import", apply_record_import)
    monkeypatch.setattr(organizations, "get_primary", get_primary)
    monkeypatch.setattr(ctem_scope_gate_store, "recheck_source_unmatched", recheck_source_unmatched)
    monkeypatch.setattr(ctem_scope_gate_store, "count_source_unmatched", count_source_unmatched)
    monkeypatch.setattr(audit, "log_audit", log_audit)
    return state


@pytest.mark.asyncio
async def test_a_cut_during_the_recheck_keeps_the_inventory_and_owes_the_recheck(
    run_stubs: dict[str, Any], redis: _Redis
) -> None:
    async def cut(_batch: int) -> dict[str, int]:
        raise asyncio.CancelledError()

    run_stubs["recheck"] = cut
    sync = _sync()
    db = _Db(sync, overdue_rows=[])
    with pytest.raises(asyncio.CancelledError):
        await osync.run_due_syncs(cast(Any, db), now=NOW)
    # The inventory was committed before the recheck: the worker stop never rolled it back.
    assert db.committed == [1, 2, 3]
    # Its audit entry was flushed before that commit: the committed write is never left without one.
    assert run_stubs["audits"] == 1 and db.calls.index("audit") < db.calls.index("commit")
    result = sync.last_result
    assert result["rows_written"] == 3 and result["inventory_committed_at"]
    assert result["source_recheck_pending"] is True and result["recheck_interrupted_at"]
    assert not result.get("error") and "retry_attempt" not in result
    # The run finished: the schedule takes over, the next run drains the recheck.
    assert sync.last_run_at is not None and sync.next_run_at == osync.next_run(sync, NOW)


@pytest.mark.asyncio
async def test_the_next_run_drains_the_recheck_a_cut_left(run_stubs: dict[str, Any], redis: _Redis) -> None:
    sync = _sync(last_result={"added": 3, "source_recheck_pending": True, "rows_written": 3})
    db = _Db(sync, overdue_rows=[])
    assert await osync.run_due_syncs(cast(Any, db), now=NOW) == 1
    assert run_stubs["rounds"] >= 1
    # One audit entry per run, written before the checkpoint, never a second one at the end.
    assert run_stubs["audits"] == 1
    assert not sync.last_result.get("source_recheck_pending")
    assert sync.last_result["phases"]["read_seconds"] >= 0


VERSION_DEBT = {
    "since": "2026-12-20T05:17:00+00:00",
    "after": ["2026-12-01T00:00:00+00:00", str(uuid.UUID(int=7))],
    "again": False,
}


@pytest.mark.asyncio
async def test_a_run_that_changed_no_software_takes_the_version_recheck_owed(
    monkeypatch: pytest.MonkeyPatch, run_stubs: dict[str, Any], redis: _Redis
) -> None:
    """#6607: the flag clears only once the candidates ran out."""
    from app.services.ctem.scoping import scope_gate_store as ctem_scope_gate_store

    seen: list[Any] = []
    ends = False

    async def stored_products(_db: Any, *, source: str, **_kw: Any) -> tuple[list[str], list[str]]:
        assert source == "defender"
        return ["Google Chrome"], ["Google Chrome", "macOS"]

    async def recheck(_db: Any, *, matcher: Any, **_kw: Any) -> dict[str, int]:
        seen.append((matcher.after, matcher.products, matcher.written))
        matcher.exhausted, matcher.unfinished = ends, not ends
        return {}

    monkeypatch.setattr(ctem_scope_gate_store, "stored_products", stored_products)
    monkeypatch.setattr(ctem_scope_gate_store, "recheck_version_unverified", recheck)
    sync = _sync(last_result={"version_recheck_pending": dict(VERSION_DEBT)})
    assert await osync.run_due_syncs(cast(Any, _Db(sync, overdue_rows=[])), now=NOW) == 1
    after = (datetime(2026, 12, 1, tzinfo=UTC), uuid.UUID(int=7))
    assert seen[0] == (after, ["Google Chrome"], ["Google Chrome", "macOS"])
    assert "software_changed" not in sync.last_result
    assert sync.last_result["version_recheck_pending"] == VERSION_DEBT

    ends = True
    sync.next_run_at = NOW
    assert await osync.run_due_syncs(cast(Any, _Db(sync, overdue_rows=[])), now=NOW) == 1
    assert "version_recheck_pending" not in sync.last_result


@pytest.mark.asyncio
async def test_a_provider_error_keeps_the_version_recheck_owed(
    monkeypatch: pytest.MonkeyPatch, run_stubs: dict[str, Any], redis: _Redis
) -> None:
    from app.services.inventory import platform_import as imp

    async def failed_read(_db: Any, **_kw: Any) -> tuple[SimpleNamespace, None]:
        plan = _plan()
        plan.error = "Defender answered 500"
        return plan, None

    monkeypatch.setattr(imp, "preview_import", failed_read)
    sync = _sync(last_result={"version_recheck_pending": dict(VERSION_DEBT)})
    assert await osync.run_due_syncs(cast(Any, _Db(sync, overdue_rows=[])), now=NOW) == 1
    assert sync.last_result["error"] == "Defender answered 500"
    assert sync.last_result["version_recheck_pending"] == VERSION_DEBT


@pytest.mark.asyncio
async def test_a_run_names_the_devices_whose_software_stayed_throttled_and_is_retried(
    monkeypatch: pytest.MonkeyPatch, run_stubs: dict[str, Any], redis: _Redis
) -> None:
    """#6836: the names beside the count; what the read left unread still retries the whole sync."""
    from app.services.inventory import platform_import as imp

    async def throttled_read(_db: Any, **_kw: Any) -> tuple[SimpleNamespace, None]:
        plan = _plan()
        plan.software_error = FailureText("intune: throttled, retry later", FailureKind.THROTTLED)
        plan.software_unread, plan.software_unread_names = {"d1", "d2"}, ["PC-1", "PC-2"]
        return plan, None

    monkeypatch.setattr(imp, "preview_import", throttled_read)
    sync = _sync(source="intune")
    assert await osync.run_due_syncs(cast(Any, _Db(sync, overdue_rows=[])), now=NOW) == 1
    assert sync.last_result["software_unread"] == 2
    assert sync.last_result["software_unread_names"] == ["PC-1", "PC-2"]
    assert sync.last_result["transient"] is True and sync.next_run_at == NOW + osync.RETRY_DELAYS[0]


@pytest.mark.asyncio
async def test_the_signal_side_stops_on_its_wall_budget_and_stays_owed(
    monkeypatch: pytest.MonkeyPatch, run_stubs: dict[str, Any], redis: _Redis
) -> None:
    monkeypatch.setattr(osync, "RECHECK_WALL_SECONDS", 0.05)

    async def slow(batch: int) -> dict[str, int]:
        await asyncio.sleep(0.03)
        return {"to_validate": batch}  # a full batch every round: never ends short

    run_stubs["recheck"] = slow
    sync = _sync()
    db = _Db(sync, overdue_rows=[])
    assert await osync.run_due_syncs(cast(Any, db), now=NOW) == 1
    assert run_stubs["rounds"] < osync.RECHECK_MAX_ROUNDS
    assert sync.last_result["source_recheck_pending"] is True
    assert sync.last_result["signal_recheck"]
    assert not sync.last_result.get("error")


@pytest.mark.asyncio
async def test_a_cut_before_the_checkpoint_never_inherits_a_spent_budget_or_a_stale_queue(
    monkeypatch: pytest.MonkeyPatch, run_stubs: dict[str, Any], redis: _Redis
) -> None:
    from app.services.inventory import platform_import as imp

    async def cut_read(db: _Db, **_kw: Any) -> Any:
        raise asyncio.CancelledError()

    stale = {
        "added": 233,
        "transient": True,
        "interrupted": True,
        "error": osync.INTERRUPTED_ERROR,
        "retry_attempt": 3,
        "retry_at": "2026-12-16T11:45:30+00:00",
        "queued_behind_writer": True,
    }
    sync = _sync(last_result=dict(stale), last_run_at=NOW - timedelta(days=5))
    db = _Db(sync, overdue_rows=[])
    monkeypatch.setattr(imp, "preview_import", cut_read)
    with pytest.raises(asyncio.CancelledError):
        await osync.run_due_syncs(cast(Any, db), now=NOW)
    result = sync.last_result
    assert result["interrupted"] is True and result["retry_attempt"] == 1
    assert "queued_behind_writer" not in result
    assert result["retry_at"] != stale["retry_at"]
    assert NOW < sync.next_run_at <= NOW + osync.RETRY_DELAYS[0]


def test_an_interrupted_run_never_counts_as_a_spent_retry() -> None:
    sync = _sync(last_result={"transient": True, "interrupted": True, "retry_attempt": 3})
    assert osync._prior_attempts(sync) == 0
    sync = _sync(last_result={"transient": True, "retry_attempt": 2})
    assert osync._prior_attempts(sync) == 2


def test_a_daily_sync_without_a_finished_run_for_a_day_is_overdue() -> None:
    later = NOW + timedelta(hours=20)
    stuck = _sync(last_run_at=NOW - timedelta(days=5), next_run_at=later, last_result={"transient": True})
    assert osync.overdue(stuck, NOW)
    fresh = _sync(last_run_at=NOW - timedelta(hours=3), next_run_at=later)
    assert not osync.overdue(fresh, NOW)
    soon = _sync(last_run_at=NOW - timedelta(days=5), next_run_at=NOW + timedelta(minutes=5))
    assert not osync.overdue(soon, NOW)
    just_tried = _sync(
        last_run_at=NOW - timedelta(days=5),
        next_run_at=later,
        last_result={"transient": True, "started_at": (NOW - timedelta(minutes=10)).isoformat()},
    )
    assert not osync.overdue(just_tried, NOW)
    own_failure = _sync(last_run_at=NOW - timedelta(days=5), next_run_at=later, last_result={"error": "no token"})
    assert not osync.overdue(own_failure, NOW)
    paused = _sync(last_run_at=None, next_run_at=later, paused_reason="Save it again.")
    assert not osync.overdue(paused, NOW)
    once = _sync(frequency="once", last_run_at=None, next_run_at=None)
    assert not osync.overdue(once, NOW)


@pytest.mark.asyncio
async def test_a_tick_queues_an_overdue_sync_and_runs_it(run_stubs: dict[str, Any], redis: _Redis) -> None:
    sync = _sync(last_run_at=NOW - timedelta(days=5), next_run_at=NOW + timedelta(hours=20))
    db = _Db(sync, overdue_rows=None)
    assert await osync.run_due_syncs(cast(Any, db), now=NOW) == 1
    assert sync.last_result["rows_written"] == 3 and not sync.last_result.get("error")
    assert sync.last_run_at is not None and sync.last_run_at > NOW - timedelta(minutes=1)
