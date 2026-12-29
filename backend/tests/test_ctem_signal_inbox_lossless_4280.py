"""The signal inbox never loses a delivery (#4280).

On ctem.one the inbox held 1.16M deliveries and recorded 0 to 2 per pass. A delivery was
DELETED after 10 timeouts or 5 failures (OpenCTI never resends a webhook), and the claim added
one attempt to all 200 rows of a batch up front, so a pod killed mid-batch moved them toward that
delete without a recording. Now: a claim is a lease and spends no attempt, a row past a cap is
dead-lettered (kept, replayable), fresh deliveries are claimed first, and the claim is sized to
the time left. No DB: the statements are compiled and read.
"""

from __future__ import annotations

import ast
import inspect
import time
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy.dialects import postgresql

from app.services.ctem.cases import inbox_drain
from app.services.ctem.signals import signal_inbox as inbox


def _sql(statement: Any) -> str:
    return str(statement.compile(dialect=postgresql.dialect()))


class _Session:
    """Answers each SELECT with the next list of rows; records every statement."""

    def __init__(self, answers: list[list[Any]]) -> None:
        self.answers = list(answers)
        self.statements: list[Any] = []

    async def execute(self, statement: Any) -> Any:
        self.statements.append(statement)
        rows = self.answers.pop(0) if type(statement).__name__.lower() == "select" and self.answers else []
        return SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: rows), rowcount=len(rows))


def _row(row_id: Any, attempts: int = 0) -> Any:
    return SimpleNamespace(id=row_id, attempts=attempts, created_at=row_id)


async def test_a_claim_sets_a_lease_and_never_moves_the_attempts() -> None:
    """A pod killed mid-batch (no cancellation, no give-back) leaves the claimed rows' attempts as they were."""
    db = _Session([[_row(1)], [_row(2, attempts=3)]])
    now = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)
    rows = await inbox.claim(db, 4, now=now)
    assert [row.id for row in rows] == [1, 2]
    update = _sql(db.statements[-1])
    assert update.startswith("UPDATE ctem_signal_inbox SET claimed_until")
    assert "attempts" not in update


async def test_the_claim_skips_dead_letters_and_live_leases() -> None:
    db = _Session([[], []])
    await inbox.claim(db, 10)
    for select in db.statements:
        sql = _sql(select)
        assert "dead_lettered_at IS NULL" in sql
        assert "claimed_until IS NULL OR ctem_signal_inbox.claimed_until <" in sql
        assert "FOR UPDATE SKIP LOCKED" in sql


async def test_fresh_deliveries_are_claimed_first_newest_first_within_their_share() -> None:
    """A new detection records within one pass while a 1M backlog drains behind it."""
    db = _Session([[_row(9)], [], [], [_row(1), _row(2)]])
    rows = await inbox.claim(db, 8)
    # #4973, #5235: the other-kinds and retry lanes read between the fresh lane and the backlog; empty here,
    # their shares go back.
    fresh, backlog = (_sql(s) for s in (db.statements[0], db.statements[3]))
    assert "created_at >=" in fresh and "ORDER BY ctem_signal_inbox.created_at DESC" in fresh
    assert "LIMIT %(param_1)s" in fresh
    assert db.statements[0]._limit_clause.value == max(1, int(8 * inbox.FRESH_SHARE))
    assert "ORDER BY ctem_signal_inbox.attempts, ctem_signal_inbox.created_at" in backlog
    assert "NOT IN" in backlog
    assert db.statements[3]._limit_clause.value == 7
    assert [row.id for row in rows] == [9, 1, 2]


async def test_a_full_fresh_lane_skips_the_backlog_read() -> None:
    db = _Session([[_row(i) for i in range(2)]])
    rows = await inbox.claim(db, 2)
    assert len(rows) == 2
    assert [type(s).__name__.lower() for s in db.statements] == ["select", "update"]


async def test_the_claim_is_sized_to_the_time_left(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.core import database

    asked: list[int] = []

    class _Ctx:
        async def __aenter__(self) -> _Ctx:
            return self

        async def __aexit__(self, *_exc: Any) -> bool:
            return False

        async def commit(self) -> None:
            return None

    async def claim(_db: Any, limit: int, **_k: Any) -> list[Any]:
        asked.append(limit)
        return []

    monkeypatch.setattr(database, "async_session", lambda: _Ctx())
    monkeypatch.setattr(inbox, "claim", claim)
    monkeypatch.setattr(inbox, "_record_seconds", 2.0)
    monkeypatch.setattr(inbox, "RECORD_TIMEOUT_SECONDS", 1.0)
    await inbox_drain.drain(200, deadline=time.monotonic() + 10.0)
    # About 10 s left at 2 s a recording: 4 or 5 rows, never the 200 a slow pace cannot record.
    assert asked and 1 <= asked[0] <= 5


def test_the_measured_pace_follows_the_recordings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(inbox, "_record_seconds", 1.0)
    for _ in range(40):
        inbox._note_record_time(0.01)
    assert inbox._record_seconds < 0.02


async def test_replay_puts_dead_letters_back_with_their_attempts_reset() -> None:
    db = _Session([])
    await inbox.replay_dead_letters(db, ["a", "b"])
    sql = _sql(db.statements[0])
    assert sql.startswith("UPDATE ctem_signal_inbox SET")
    for column in ("dead_lettered_at=%(dead_lettered_at)s", "attempts=%(attempts)s", "claimed_until="):
        assert column in sql
    assert "dead_lettered_at IS NOT NULL" in sql and "id IN" in sql


async def test_a_replay_of_no_named_row_writes_nothing() -> None:
    db = _Session([])
    assert await inbox.replay_dead_letters(db, []) == 0
    assert db.statements == []


class _CountSession:
    """Answers every statement with a count; records the statements."""

    def __init__(self, count: int) -> None:
        self.count = count
        self.statements: list[Any] = []

    async def execute(self, statement: Any) -> Any:
        self.statements.append(statement)
        return SimpleNamespace(scalar_one=lambda: self.count)


async def test_the_replay_dry_run_counts_only_the_named_dead_letters() -> None:
    """An id that is not dead-lettered or unknown is not replayable: the count uses the replay's own filter."""
    db = _CountSession(1)
    assert await inbox.count_dead_letters(db, ["a", "live-row"]) == 1
    sql = _sql(db.statements[0])
    assert "dead_lettered_at IS NOT NULL" in sql and "id IN" in sql


async def test_the_replay_dry_run_of_every_dead_letter_counts_them_all() -> None:
    db = _CountSession(7)
    assert await inbox.count_dead_letters(db) == 7
    sql = _sql(db.statements[0])
    assert "dead_lettered_at IS NOT NULL" in sql and "id IN" not in sql


async def test_a_dry_run_of_no_named_row_reads_nothing() -> None:
    db = _CountSession(5)
    assert await inbox.count_dead_letters(db, []) == 0
    assert db.statements == []


async def test_the_drain_pass_refreshes_the_dead_letter_gauge_without_an_admin_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    counted: list[int] = []

    async def dead_letter_count() -> int:
        counted.append(1)
        return 3

    monkeypatch.setattr(inbox, "dead_letter_count", dead_letter_count)
    monkeypatch.setattr(inbox, "_dead_letter_gauge_at", None)
    # First pass of the process: recounted.
    assert await inbox.refresh_dead_letter_gauge(now=1000.0) == 3
    # Within the interval and nothing dead-lettered: not recounted.
    assert await inbox.refresh_dead_letter_gauge(now=1001.0) is None
    # A pass that dead-lettered a delivery: recounted at once.
    assert await inbox.refresh_dead_letter_gauge(dead_lettered=1, now=1002.0) == 3
    # Past the interval (a replay or another pod moved the count): recounted.
    assert await inbox.refresh_dead_letter_gauge(now=1002.0 + inbox.DEAD_LETTER_GAUGE_REFRESH_SECONDS) == 3
    assert len(counted) == 3


async def test_the_signal_inbox_pass_calls_the_dead_letter_refresh(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services.ctem.reporting import signal_inbox_metrics as ctem_signal_inbox_metrics
    from app.services.ctem.scheduling import background_passes as ctem_background_passes
    from app.services.ctem.scheduling import pass_runs as ctem_pass_runs

    seen: list[int] = []

    async def track(_name: str, _settings: Any, work: Any) -> Any:
        return await work

    async def drain_within(**_k: Any) -> dict[str, int]:
        return {"recorded": 0, "dead_lettered": 2}

    async def nothing(**_k: Any) -> Any:
        return None

    async def refresh(*, dead_lettered: int = 0, now: float | None = None) -> int:
        seen.append(dead_lettered)
        return 0

    monkeypatch.setattr(ctem_pass_runs, "track", track)
    monkeypatch.setattr(inbox_drain, "drain_within", drain_within)
    monkeypatch.setattr(ctem_signal_inbox_metrics, "refresh_oldest_age", nothing)
    monkeypatch.setattr(ctem_signal_inbox_metrics, "check_baseline", nothing)
    monkeypatch.setattr(inbox, "refresh_dead_letter_gauge", refresh)
    await ctem_background_passes._signal_inbox(deadline=0.0)
    assert seen == [2]


async def test_the_dead_letter_list_answers_the_reason_and_no_payload() -> None:
    row = SimpleNamespace(
        id="r",
        provider="opencti",
        integration_id="i",
        event_key="update",
        attempts=10,
        created_at=1,
        dead_lettered_at=2,
        last_error="recording took over 5s",
        payload={"big": "x" * 10},
    )

    class _Count:
        def scalar_one(self) -> int:
            return 1

    class _Db:
        calls = 0

        async def execute(self, _statement: Any) -> Any:
            _Db.calls += 1
            if _Db.calls == 1:
                return _Count()
            return SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: [row]))

    listed = await inbox.dead_letters(_Db(), limit=10)
    assert listed["count"] == 1
    (only,) = listed["rows"]
    assert only["last_error"] == "recording took over 5s" and "payload" not in only


def test_only_a_recorded_or_folded_row_is_ever_deleted() -> None:
    """#4280 hard requirement: no code path deletes an unrecorded delivery.

    #4671: the rows of a batch recorded, folded or settled ``recorded_noop`` are deleted together by
    ``_delete_many`` (one statement, one transaction a batch), called by ``drain`` and by the shielded
    step of a cut batch only, on the ``settled`` list. ``_record_row`` deletes nothing: it answers True
    on its success path only, after the try, never in an except. ``absorb_waiting`` deletes the waiting
    deliveries of a batch's software signals only after their versions are written on the batch's row, in
    the same transaction: the row that records carries them, so none is lost.
    """
    source = inspect.getsource(inbox)
    tree = ast.parse(source)
    deleters = {
        node.name
        for node in ast.walk(tree)
        if isinstance(node, ast.AsyncFunctionDef | ast.FunctionDef)
        and any(isinstance(call, ast.Call) and getattr(call.func, "id", "") == "delete" for call in ast.walk(node))
    }
    assert deleters == {"_delete_many", "absorb_waiting"}
    absorb = inspect.getsource(inbox.absorb_waiting)
    written = absorb.index("update(Row)")
    deleted = absorb.index("delete(Row)")
    assert written < deleted < absorb.index("await db.commit()")
    many = {
        node.name
        for module in (inbox, inbox_drain)
        for node in ast.walk(ast.parse(inspect.getsource(module)))
        if isinstance(node, ast.AsyncFunctionDef | ast.FunctionDef)
        and any(
            isinstance(call, ast.Call)
            and "_delete_many" in (getattr(call.func, "id", ""), getattr(call.func, "attr", ""))
            for call in ast.walk(node)
        )
    }
    assert many == {"drain", "_settle_cut_batch"}
    drain = inspect.getsource(inbox_drain.drain)
    assert "await ctem_signal_inbox._delete_many(settled)" in drain
    # Only the folded, the recorded_noop and the recorded rows enter ``settled``.
    assert drain.count("settled.append(") == 3
    # #5235: a row whose settling raised is skipped before ``settled.append``: it stays unsettled, leased back.
    assert "recorded = await _record_row(row, counts)" in drain
    failed = drain.split("recorded = await _record_row(row, counts)", 1)[1].split("if recorded:", 1)[0]
    assert "continue" in failed and "settled.append(" not in failed
    record_row = inspect.getsource(inbox_drain._record_row)
    assert "_delete" not in record_row
    body = record_row.split("except Exception", 1)[1]
    assert body.count("return True") == 1 and body.rstrip().endswith("return True")


async def test_a_batch_deletes_its_settled_rows_in_one_statement(monkeypatch: pytest.MonkeyPatch) -> None:
    """#4671: one delete a batch, never one a row: 200 recorded deliveries, one ``_delete_many`` call."""
    from types import SimpleNamespace

    from app.core import database

    rows = [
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
        for i in range(200)
    ]
    calls: list[list[Any]] = []

    class _Session:
        async def __aenter__(self) -> Any:
            return self

        async def __aexit__(self, *_e: Any) -> bool:
            return False

        async def commit(self) -> None:
            return None

    async def claim(_db: Any, limit: int, **_k: Any) -> list[Any]:
        return rows[:limit]

    async def record(*_a: Any, **_k: Any) -> bool:
        return True

    async def delete_many(row_ids: list[Any]) -> None:
        calls.append(list(row_ids))

    async def nothing(_batch: Any, **_k: Any) -> set[Any]:
        return set()

    monkeypatch.setattr(database, "async_session", lambda: _Session())
    monkeypatch.setattr(inbox, "claim", claim)
    monkeypatch.setattr(inbox_drain, "record", record)
    monkeypatch.setattr(inbox, "_superseded", nothing)
    monkeypatch.setattr(inbox, "settles_as_noop", lambda *_a, **_k: False)
    monkeypatch.setattr(inbox, "_delete_many", delete_many)
    counts = await inbox_drain.drain(200)
    assert counts["recorded"] == 200
    assert len(calls) == 1 and sorted(calls[0]) == list(range(200))


async def test_the_pass_settings_name_the_lease_and_the_fresh_lane() -> None:
    from app.services.ctem.scheduling import pass_runs as ctem_pass_runs

    settings = ctem_pass_runs.signal_inbox_settings()
    assert settings["claim_lease_seconds"] == inbox.CLAIM_LEASE_SECONDS
    assert settings["fresh_share"] == inbox.FRESH_SHARE
