# SPDX-License-Identifier: Apache-2.0

"""#6134: the new-signal recheck decided about 25 rows a minute on an EDR burst with a slow OpenCTI.

Three causes, all in the reads of ``recheck_new``: its bulk CVE read had no seconds cap (half of the window,
whatever the answered reads took) and no back-off after timeouts; its threat and fixed-version prefetch was not
bounded by the measured cost per row; and the first row its deadline cut deferred every row behind it, even the
rows whose reads the bulk read had already answered. Now the recheck takes the lookup retry's bounds (#6010) on
its own lane (``BULK_LANE_NEW``), and the rows behind a cut row are decided when the session cache holds every
read they need; only the rows actually unprepared are deferred, and only the cut row is rotated.
"""

from __future__ import annotations

import time
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from app.services.ctem.assets import cve_software as ctem_cve_software
from app.services.ctem.scoping import scope_gate as gate
from app.services.ctem.scoping import scope_gate_store as store

NOW = datetime(2026, 12, 18, 9, 0, tzinfo=UTC)
BUDGET = 20.0


def _row(n: int) -> Any:
    return SimpleNamespace(
        id=f"row-{n:04d}",
        n=n,
        organization_id="org",
        state="new",
        decision=None,
        updated_at=NOW - timedelta(hours=2, seconds=-n),
        gate_attempted_at=None,
        recorded_by=None,
    )


def _cve(n: int) -> str:
    return f"CVE-2026-{n + 10000:05d}"


def _facts(n: int) -> gate.SignalFacts:
    return gate.SignalFacts(
        trigger_path="new_vulnerability",
        lens="world",
        subject_kind="vulnerability",
        subject_ref=_cve(n),
        source_provider="opencti",
        evidence={"cve": _cve(n)},
    )


class _Nested:
    async def __aenter__(self) -> _Nested:
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False


class _Backlog:
    """A session over ``new`` rows: each select answers the oldest still new past the grace, up to its limit."""

    def __init__(self, rows: list[Any]) -> None:
        self.rows = rows
        self.info: dict[str, Any] = {}

    async def execute(self, statement: Any) -> Any:
        limit = statement._limit_clause.value
        due = [r for r in self.rows if r.state == "new" and r.updated_at < NOW - store.UNDECIDED_GRACE]
        picked = sorted(due, key=lambda r: r.updated_at)[:limit]
        return SimpleNamespace(scalars=lambda: iter(picked))

    def begin_nested(self) -> _Nested:
        return _Nested()

    def in_nested_transaction(self) -> bool:
        return False

    async def commit(self) -> None:
        return None


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """A fake monotonic clock and no I/O but the doubles each test sets; a bulk CVE read that never answers."""
    now = SimpleNamespace(t=0.0, decided=[], read=[], bulk_timeouts=[], row_seconds=0.0, slow={})

    async def _none(*_a: Any, **_kw: Any) -> None:
        return None

    async def _scenarios(_db: Any, *, user_id: Any, timeout: float | None = None) -> gate.ScenarioIndex:
        return gate.ScenarioIndex()

    async def _evaluate(_db: Any, row: Any, **_kw: Any) -> None:
        now.decided.append(row.id)
        row.state = "to_validate"
        row.updated_at = NOW

    async def _remote(_db: Any, row: Any, facts: Any, *_a: Any, **_kw: Any) -> Any:
        now.read.append(row.id)
        now.t += now.slow.get(row.id, now.row_seconds)
        return facts

    async def _never_answers(_db: Any, _reader: Any, _cves: list[str], *, stats: dict[str, float], **_kw: Any) -> Any:
        # OpenCTI never answers: the read runs to the deadline it was given (at most the 20 s of the issue).
        timeout = ctem_cve_software.read_timeout()
        now.bulk_timeouts.append(timeout)
        now.t += min(timeout or 0.0, 20.0)
        stats["bulk_timeouts"] = stats.get("bulk_timeouts", 0.0) + 1
        return {}, ctem_cve_software.LOOKUP_FAILED

    monkeypatch.setattr(time, "monotonic", lambda: now.t)
    monkeypatch.setattr(store, "_profile", _none)
    monkeypatch.setattr(store, "_primary_assets", _none)
    monkeypatch.setattr(store, "default_scenario_reader", _none)
    monkeypatch.setattr(store, "read_scenarios", _scenarios)
    monkeypatch.setattr(store, "scenario_reader", lambda _row, _fallback: "reader")
    monkeypatch.setattr(store, "facts_of", lambda row: _facts(row.n))
    monkeypatch.setattr(store, "threat_opencti_id", lambda _facts: None)
    monkeypatch.setattr(gate, "matched_cve_ids", lambda facts: [facts.subject_ref])
    monkeypatch.setattr(store, "_with_remote_software", _remote)
    monkeypatch.setattr(store, "evaluate", _evaluate)
    monkeypatch.setattr(ctem_cve_software, "cves_bulk", _never_answers)
    monkeypatch.setattr(store, "_new_backlog", None)
    monkeypatch.setattr(store, "_previous_new_pass", None)
    return now


def _decided(counts: dict[str, int]) -> int:
    return sum(n for state, n in counts.items() if state not in ("deferred", "batches", "failed"))


async def test_a_bulk_read_that_never_answers_stops_at_its_cap_and_the_next_passes_skip_it(
    clock: SimpleNamespace,
) -> None:
    rows = [_row(n) for n in range(25)]
    db = _Backlog(rows)
    clock.row_seconds = 0.1
    counts = await store.recheck_new(db, now=NOW, batch=25, deadline=BUDGET)  # type: ignore[arg-type]

    # The read was given its cap, never half of the window (about 7.5 s here).
    assert clock.bulk_timeouts == [pytest.approx(store.bulk_read_cap(store.BULK_LANE_NEW))]
    assert store.bulk_read_cap(store.BULK_LANE_NEW) == store.BULK_READ_SECONDS_FLOOR
    # The pass still decided rows from their own reads.
    assert _decided(counts) == 25
    # The next pass of the process skips the read (one timeout in a row: one pass), the one after reads it again.
    assert store._bulk_read_run(store.BULK_LANE_NEW)
    more = [_row(n) for n in range(100, 125)]
    await store.recheck_new(_Backlog(more), now=NOW, batch=25, deadline=clock.t + BUDGET)  # type: ignore[arg-type]
    assert len(clock.bulk_timeouts) == 1
    assert not store._bulk_read_run(store.BULK_LANE_NEW)
    # The lookup retry's lane is untouched (#6010 unchanged).
    assert not store._bulk_read_skipped(store.BULK_LANE_LOOKUP)
    assert store._bulk_read_backoff == {"timeouts": 0, "skip": 0, "skipping": 0}


async def test_one_unprepared_row_no_longer_defers_the_rows_whose_reads_are_cached(
    clock: SimpleNamespace,
) -> None:
    rows = [_row(n) for n in range(25)]
    db = _Backlog(rows)
    # Rows 4-25 (indexes 3-24) have every read answered in the session cache: the CVE software and fixed versions.
    for n in range(3, 25):
        store._session_put(db, ("cve_software", "reader", (_cve(n),)), (("openssl",), gate.LOOKUP_READ))  # type: ignore[arg-type]
        store._session_put(db, ("cve_fixes", "reader", (_cve(n),)), (((), "none"), gate.LOOKUP_READ))  # type: ignore[arg-type]
    until = BUDGET - store.decide_reserve(25, BUDGET)
    # Row 3 (index 2) is the one the reads stop at: its own read carries the clock past the read deadline.
    clock.row_seconds = 0.1
    clock.slow["row-0002"] = until

    counts = await store.recheck_new(db, now=NOW, batch=25, deadline=BUDGET)  # type: ignore[arg-type]

    assert clock.read == ["row-0000", "row-0001", "row-0002"]
    assert clock.decided == [r.id for r in rows if r.id != "row-0002"]
    assert counts == {"to_validate": 24, "deferred": 1}
    # Only row 3 is rotated; it stays new.
    assert rows[2].state == "new" and rows[2].gate_attempted_at == NOW
    assert all(r.gate_attempted_at is None for r in rows if r is not rows[2])


async def test_a_row_without_cached_reads_behind_the_cut_keeps_its_place(clock: SimpleNamespace) -> None:
    rows = [_row(n) for n in range(10)]
    db = _Backlog(rows)
    for n in (4, 6):
        store._session_put(db, ("cve_software", "reader", (_cve(n),)), (("openssl",), gate.LOOKUP_READ))  # type: ignore[arg-type]
        store._session_put(db, ("cve_fixes", "reader", (_cve(n),)), (((), "none"), gate.LOOKUP_READ))  # type: ignore[arg-type]
    # A failure kept for a key is never taken as read: it may be a read the deadline cut (#4409).
    store._session_put(db, ("failed", "cve_software", "reader", (_cve(5),)), ((), ctem_cve_software.LOOKUP_FAILED))  # type: ignore[arg-type]
    # Row 4 (index 3) carries the clock to the read deadline, as row 3 does above.
    clock.slow["row-0003"] = BUDGET - store.decide_reserve(10, BUDGET)

    counts = await store.recheck_new(db, now=NOW, batch=10, deadline=BUDGET)  # type: ignore[arg-type]

    assert clock.decided == ["row-0000", "row-0001", "row-0002", "row-0004", "row-0006"]
    assert counts == {"to_validate": 5, "deferred": 5}
    assert rows[3].gate_attempted_at == NOW
    assert all(rows[n].gate_attempted_at is None and rows[n].state == "new" for n in (5, 7, 8, 9))


async def test_a_burst_with_a_slow_opencti_decides_far_more_than_25_rows_a_minute(clock: SimpleNamespace) -> None:
    rows = [_row(n) for n in range(4000)]
    db = _Backlog(rows)
    clock.row_seconds = 0.3
    decided = 0
    phases: list[dict[str, float]] = []
    for _pass in range(2):
        start = clock.t
        progress = store.LookupRetryProgress()
        totals = await store.drain_new(
            db,  # type: ignore[arg-type]
            now=NOW,
            batch=25,
            budget_seconds=30.0,
            clock=lambda: clock.t,
            deadline=start + 30.0,
            progress=progress,
        )
        decided += _decided(totals)
        phases.append(dict(progress.phases))
    assert clock.t <= 60.0 + 2 * store.DECIDE_FLOOR_SECONDS * 2
    # Before #6134 every batch spent half of its window (up to the 20 s read) in the bulk read: about 25 a minute.
    assert decided >= 100
    # The read was capped, then skipped on the rest of the pass and on the next pass.
    assert clock.bulk_timeouts == [pytest.approx(store.BULK_READ_SECONDS_FLOOR)]
    assert phases[0]["bulk_cap"] == store.BULK_READ_SECONDS_FLOOR
    assert phases[1]["bulk_skipped"] == 1


def test_the_lanes_keep_their_own_measures() -> None:
    store._note_bulk_answered(4.0, store.BULK_LANE_NEW)
    assert store.bulk_read_cap(store.BULK_LANE_NEW) == pytest.approx(
        min(store.BULK_READ_SECONDS_CEIL, 4.0 * store.BULK_READ_MARGIN)
    )
    assert store.bulk_read_cap() == store.BULK_READ_SECONDS_FLOOR
    store._measure_prefetch(4, 9.0, cut=False, lane=store.BULK_LANE_NEW)
    assert store._new_prefetch_row_cost[0] is not None and store._prefetch_row_cost[0] is None
    store._note_bulk_read(timed_out=True, lane=store.BULK_LANE_NEW)
    assert store._bulk_read_skipped(store.BULK_LANE_NEW) and not store._bulk_read_skipped()
