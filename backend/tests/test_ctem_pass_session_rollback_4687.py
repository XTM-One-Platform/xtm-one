# SPDX-License-Identifier: Apache-2.0

"""#4687: a decide pass cut mid-batch left its session dirty and the next run failed.

A CTEM decide pass (the lookup retry, the new-signal recheck) cancelled past its budget, or hit
by a lost or timed-out database connection, kept a dead transaction: the per-row guard of
``_decide_rows`` swallowed the connection error and went on with the same session, and nothing
rolled the session back after the cancellation, so a later commit raised ``PendingRollbackError``
and the run was recorded ``failed``. Now:

- a connection-level error leaves the per-row guard and ends the batch (a row's own error still
  counts ``failed`` and the batch goes on);
- ``_decide_within`` rolls the session back (shielded, bounded, the connection discarded when the
  rollback cannot run) on a cancellation, a self-stop and a lost connection;
- a lost connection ends the run ``partial`` (``connection_lost``), a cancellation ``interrupted``;
- the next run of the same pass starts clean and completes.

dev-docs/ctem-cases.md section 9bis.3 is the contract.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy.exc import DBAPIError, PendingRollbackError

from app.services.ctem.core import pass_records
from app.services.ctem.scheduling import background_passes as passes
from app.services.ctem.scheduling import pass_budget
from app.services.ctem.scheduling import pass_runs as ctem_pass_runs
from app.services.ctem.scoping import gate_reads
from app.services.ctem.scoping import scope_gate as gate
from app.services.ctem.scoping import scope_gate_store as store
from app.services.ctem.signals import signal_inbox as ctem_signal_inbox

NOW = datetime(2026, 12, 10, 14, 0, tzinfo=UTC)


def _lost() -> DBAPIError:
    return DBAPIError("SELECT 1", {}, ConnectionResetError("connection lost"), connection_invalidated=True)


class _Connection:
    """The pooled connection the sessions share: a transaction left open on it poisons the next user."""

    def __init__(self) -> None:
        self.dirty = False
        self.invalidated = 0


class _Session:
    """A session on the shared connection: its work opens a transaction, rollback or invalidate ends it.

    Like a pooled connection whose dead transaction was never rolled back, a commit on a connection
    left dirty by an earlier session raises ``PendingRollbackError``.
    """

    connection = _Connection()
    rollbacks = 0
    commits = 0

    async def __aenter__(self) -> _Session:
        if type(self).connection.dirty:
            self.inherited_dirty = True
        else:
            self.inherited_dirty = False
        return self

    async def __aexit__(self, *exc: object) -> bool:
        # The close under a cancellation never runs its own rollback: the transaction stays open.
        return False

    def begin(self) -> None:
        if self.inherited_dirty:
            raise PendingRollbackError("Can't reconnect until invalid transaction is rolled back.")
        type(self).connection.dirty = True

    async def commit(self) -> None:
        if type(self).connection.dirty and getattr(self, "inherited_dirty", False):
            raise PendingRollbackError("Can't reconnect until invalid transaction is rolled back.")
        type(self).connection.dirty = False
        type(self).commits += 1

    async def rollback(self) -> None:
        type(self).connection.dirty = False
        type(self).rollbacks += 1

    async def invalidate(self) -> None:
        type(self).connection.dirty = False
        type(self).connection.invalidated += 1


@pytest.fixture
def pass_env(monkeypatch: pytest.MonkeyPatch) -> dict[str, list[Any]]:
    """The lookup retry as the loop runs it: the real ``track`` with its records captured, no Redis."""
    import app.core.database as database

    seen: dict[str, list[Any]] = {"ends": [], "cancelled": []}
    _Session.connection = _Connection()
    _Session.rollbacks = 0
    _Session.commits = 0

    async def _due() -> bool:
        return True

    async def _not_paused() -> bool:
        return False

    async def _ready(_deadline: float) -> bool:
        return True

    async def _write(_name: str, record: dict[str, Any]) -> None:
        if record.get("finished_at"):
            seen["ends"].append(dict(record))

    async def _nothing(*_a: Any, **_kw: Any) -> None:
        return None

    async def _read(_name: str) -> None:
        return None

    async def _record_cancel(name: str) -> None:
        seen["cancelled"].append(name)

    monkeypatch.setattr(store, "lookup_retry_due", _due)
    monkeypatch.setattr(passes, "_paused", _not_paused)
    monkeypatch.setattr(gate_reads, "gate_reads_ready", _ready)
    fresh: dict[tuple[Any, ...], tuple[float, Any]] = {}
    monkeypatch.setattr(ctem_signal_inbox, "shared_gate_reads", lambda: fresh)
    monkeypatch.setattr(database, "async_session", _Session)
    monkeypatch.setattr(ctem_pass_runs, "_write", _write)
    monkeypatch.setattr(ctem_pass_runs, "_append_history", _nothing)
    monkeypatch.setattr(ctem_pass_runs, "_beat", _nothing)
    monkeypatch.setattr(ctem_pass_runs, "_stop_beat", _nothing)
    monkeypatch.setattr(pass_records, "read", _read)
    monkeypatch.setattr(ctem_pass_runs, "lookup_retry_settings", dict)
    monkeypatch.setattr(passes, "_record_cancel", _record_cancel)
    monkeypatch.setattr(pass_budget, "PASS_BUDGET_SECONDS", 0.1)
    monkeypatch.setattr(pass_budget, "PASS_GRACE_SECONDS", 0.2)
    return seen


async def _clean_retry(db: Any, *, deadline: float, progress: Any, **_kw: Any) -> dict[str, int]:
    db.begin()
    progress.selected = 2
    return {"to_validate": 2}


async def test_a_pass_cancelled_mid_batch_rolls_back_and_the_next_run_completes(
    pass_env: dict[str, list[Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    # The self-stop lies past the hard limit: run_pass cancels the batch mid-statement.
    monkeypatch.setattr(passes, "LOOKUP_RETRY_STOP_SECONDS", 5.0)

    async def _stuck(db: Any, *, deadline: float, progress: Any, **_kw: Any) -> dict[str, int]:
        db.begin()
        progress.selected = 50
        await asyncio.sleep(60)
        raise AssertionError("unreachable")

    monkeypatch.setattr(store, "recheck_lookup_failed", _stuck)
    await passes.run_pass("lookup retry", passes._lookup_retry)
    assert pass_env["cancelled"] == ["lookup retry"]
    assert _Session.rollbacks == 1 and not _Session.connection.dirty
    (cut,) = pass_env["ends"]
    assert cut["state"] == pass_records.INTERRUPTED
    assert cut["error"] in (ctem_pass_runs.CANCELLED_PAST_BUDGET, ctem_pass_runs.CANCELLED_EARLY)

    monkeypatch.setattr(store, "recheck_lookup_failed", _clean_retry)
    await passes.run_pass("lookup retry", passes._lookup_retry)
    nxt = pass_env["ends"][-1]
    assert nxt["state"] == pass_records.COMPLETED, nxt
    assert nxt["outcome"]["to_validate"] == 2 and "error" not in nxt


async def test_a_lost_connection_ends_the_run_partial_and_the_next_run_completes(
    pass_env: dict[str, list[Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(passes, "LOOKUP_RETRY_STOP_SECONDS", 0.1)

    async def _dropped(db: Any, *, deadline: float, progress: Any, **_kw: Any) -> dict[str, int]:
        db.begin()
        progress.selected = 50
        progress.committed = {"to_validate": 25}
        raise _lost()

    monkeypatch.setattr(store, "recheck_lookup_failed", _dropped)
    await passes.run_pass("lookup retry", passes._lookup_retry)
    assert pass_env["cancelled"] == []
    assert _Session.rollbacks == 1 and not _Session.connection.dirty
    (cut,) = pass_env["ends"]
    assert cut["state"] == pass_records.PARTIAL, cut
    outcome = dict(cut["outcome"])
    outcome.pop("phases", None)
    assert outcome == {"to_validate": 25, "deferred": 25, "stopped": 1, "connection_lost": 1}
    assert ctem_pass_runs.decided_rows(cut) == 25

    monkeypatch.setattr(store, "recheck_lookup_failed", _clean_retry)
    await passes.run_pass("lookup retry", passes._lookup_retry)
    assert pass_env["ends"][-1]["state"] == pass_records.COMPLETED


async def test_a_rollback_that_cannot_run_discards_the_connection() -> None:
    class _Broken(_Session):
        async def rollback(self) -> None:
            raise _lost()

    _Session.connection = _Connection()
    db = _Broken()
    db.inherited_dirty = False
    db.begin()
    await passes.release_session(db, "lookup retry")
    assert _Session.connection.invalidated == 1 and not _Session.connection.dirty


async def test_the_release_finishes_even_when_cancelled_again() -> None:
    released: list[str] = []

    class _Slow:
        async def rollback(self) -> None:
            await asyncio.sleep(0.05)
            released.append("rolled back")

    task = asyncio.ensure_future(passes.release_session(_Slow(), "lookup retry"))
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert released == ["rolled back"]


# ── the per-row guard ──────────────────────────────────────────────────────


class _Nested:
    async def __aenter__(self) -> _Nested:
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False


def _rows(n: int) -> list[Any]:
    return [
        SimpleNamespace(id=f"row-{i}", organization_id="org", state="new", updated_at=NOW, decision=None)
        for i in range(n)
    ]


async def _decide(rows: list[Any], evaluate: Any, monkeypatch: pytest.MonkeyPatch) -> dict[str, int]:
    monkeypatch.setattr(store, "evaluate", evaluate)
    monkeypatch.setattr(store, "scenario_reader", lambda _row, _fallback: None)
    db = SimpleNamespace(begin_nested=_Nested)
    counts: dict[str, int] = {}
    await store._decide_rows(
        db,  # type: ignore[arg-type]
        rows,
        counts,
        {None: gate.ScenarioIndex()},
        {"org": None},  # type: ignore[dict-item]
        {"org": None},  # type: ignore[dict-item]
        None,
        NOW,
        True,
        None,
        lambda _step: None,
    )
    return counts


async def test_a_rows_own_error_is_counted_and_the_batch_goes_on(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _evaluate(_db: Any, row: Any, **_kw: Any) -> None:
        if row.id == "row-1":
            raise ValueError("bad record")
        row.state = "to_validate"

    counts = await _decide(_rows(3), _evaluate, monkeypatch)
    assert counts == {"to_validate": 2, "failed": 1}


@pytest.mark.parametrize(
    "error",
    [_lost(), PendingRollbackError("Can't reconnect until invalid transaction is rolled back.")],
    ids=["connection-invalidated", "pending-rollback"],
)
async def test_a_connection_error_leaves_the_row_guard_and_ends_the_batch(
    monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    reached: list[str] = []

    async def _evaluate(_db: Any, row: Any, **_kw: Any) -> None:
        reached.append(row.id)
        if row.id == "row-1":
            raise error
        row.state = "to_validate"

    with pytest.raises(type(error)):
        await _decide(_rows(4), _evaluate, monkeypatch)
    assert reached == ["row-0", "row-1"]


def test_session_unusable_reads_connection_errors_only() -> None:
    assert store.session_unusable(_lost())
    assert store.session_unusable(PendingRollbackError("x"))
    assert not store.session_unusable(ValueError("bad record"))
    assert not store.session_unusable(DBAPIError("SELECT 1", {}, ValueError("syntax"), connection_invalidated=False))
