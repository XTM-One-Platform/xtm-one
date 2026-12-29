# SPDX-License-Identifier: Apache-2.0

"""#4409: after #4366 the new-signal recheck still decided 0 rows and re-read the same 500 every pass.

On a production platform every ``new_signal_recheck`` run spent ``prefetch 20.3 s`` of its 20 s
budget, ``decide 0.0``, ``deferred 500``: the prefetch ran past its 5 s reserve (a row's local work
around its bounded reads is not bounded), the decision step met the deadline on its first row and
threw every read away, and a deferred row kept its ``updated_at``, so the next pass selected the same
oldest rows again. Now:

- the prefetch reads the deadline before every row and between the read steps of a row; a row the
  deadline cut mid-read is not prepared;
- the rows prepared are decided even when the prefetch ran into the deadline (``DECIDE_FLOOR_SECONDS``);
- the recheck moves the ``updated_at`` of the rows it reached but left ``new``, so the next pass
  reaches the rows behind them.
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

NOW = datetime(2026, 12, 9, 3, 0, tzinfo=UTC)
BUDGET = 20.0


def _row(n: int) -> Any:
    return SimpleNamespace(
        id=f"row-{n:03d}",
        organization_id="org",
        state="new",
        decision=None,
        updated_at=NOW - timedelta(hours=2, seconds=-n),
        recorded_by=None,
    )


def _facts() -> gate.SignalFacts:
    return gate.SignalFacts(
        trigger_path="new_vulnerability",
        lens="world",
        subject_kind="vulnerability",
        subject_ref="CVE-2026-0001",
        source_provider="opencti",
        evidence={"cve": "CVE-2026-0001"},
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
        self.commits = getattr(self, "commits", 0) + 1


def _db(rows: list[Any]) -> Any:
    """The backlog double, typed as the session the store takes."""
    return _Backlog(rows)


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """A fake monotonic clock and no I/O: the profile, link index and OpenCRQ reads answer at once."""
    now = SimpleNamespace(t=0.0, decided=[], read=[], timeouts=[])

    async def _none(*_a: Any, **_kw: Any) -> None:
        return None

    async def _scenarios(_db: Any, *, user_id: Any, timeout: float | None = None) -> gate.ScenarioIndex:
        # As the OpenCRQ read does: no time left answers a cut read, never a scenario index.
        now.timeouts.append(timeout)
        if timeout is not None and timeout <= 0:
            return gate.ScenarioIndex(note=store.SCENARIOS_TIMED_OUT)
        return gate.ScenarioIndex()

    async def _evaluate(_db: Any, row: Any, **_kw: Any) -> None:
        now.decided.append(row.id)
        row.state = "to_validate"
        row.updated_at = NOW

    monkeypatch.setattr(time, "monotonic", lambda: now.t)
    monkeypatch.setattr(store, "_profile", _none)
    monkeypatch.setattr(store, "_primary_assets", _none)
    monkeypatch.setattr(store, "default_scenario_reader", _none)
    monkeypatch.setattr(store, "read_scenarios", _scenarios)
    monkeypatch.setattr(store, "scenario_reader", lambda _row, _fallback: None)
    monkeypatch.setattr(store, "facts_of", lambda _row: _facts())
    monkeypatch.setattr(store, "evaluate", _evaluate)
    return now


def _slow_rows(monkeypatch: pytest.MonkeyPatch, clock: SimpleNamespace, seconds: float) -> None:
    """Each row's whole read set takes *seconds*, whatever its read deadline (the unbounded local work)."""

    async def _remote(_db: Any, row: Any, *_a: Any, **_kw: Any) -> None:
        clock.read.append(row.id)
        clock.t += seconds

    monkeypatch.setattr(store, "_with_remote_software", _remote)


async def test_slow_reads_still_leave_the_reserve_and_decide_rows(
    clock: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    _slow_rows(monkeypatch, clock, 3.0)
    rows = [_row(n) for n in range(500)]
    progress = store.LookupRetryProgress()
    counts = await store.recheck_new(_db(rows), now=NOW, batch=500, deadline=BUDGET, progress=progress)
    decided = sum(v for k, v in counts.items() if k != "deferred")
    assert decided > 0 and counts["to_validate"] == decided
    assert decided + counts["deferred"] == 500
    # The prefetch stopped at its own bound: the decision step kept the reserve.
    assert progress.phases["prefetch"] <= BUDGET - store.DECIDE_RESERVE_SECONDS
    assert clock.t <= BUDGET


async def test_a_row_that_overruns_the_pass_deadline_never_throws_the_prepared_rows_away(
    clock: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Two rows fit, then one row's local work carries the prefetch past the pass deadline (20.3 s of 20 s
    # in production): the stop of the pass is still seconds away, the rows prepared are decided.
    durations = iter([4.0, 4.0, 13.0])

    async def _remote(_db: Any, row: Any, *_a: Any, **_kw: Any) -> None:
        clock.read.append(row.id)
        clock.t += next(durations, 1.0)

    monkeypatch.setattr(store, "_with_remote_software", _remote)
    rows = [_row(n) for n in range(10)]
    counts = await store.recheck_new(_db(rows), now=NOW, batch=10, deadline=BUDGET)
    # Before #4409 the decision met the deadline on its first row and deferred every row.
    assert clock.decided == ["row-000", "row-001"]
    assert counts == {"to_validate": 2, "deferred": 8}
    # The OpenCRQ read of the decision step had time of its own, though the pass deadline had passed.
    assert clock.timeouts and all(t is not None and t > 0 for t in clock.timeouts)


async def test_the_next_pass_selects_rows_the_previous_one_never_saw(
    clock: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    _slow_rows(monkeypatch, clock, 3.0)
    rows = [_row(n) for n in range(50)]
    db = _db(rows)

    await store.recheck_new(db, now=NOW, batch=50, deadline=clock.t + BUDGET)
    first_read, first_decided = list(clock.read), list(clock.decided)
    clock.read.clear()
    clock.decided.clear()
    await store.recheck_new(db, now=NOW, batch=50, deadline=clock.t + BUDGET)

    assert first_decided and clock.decided
    # The row the first prefetch was cut on moved behind the backlog: nothing is read twice.
    assert not set(first_read) & set(clock.read)
    assert clock.read[0] == f"row-{len(first_read):03d}"
    cut = rows[len(first_read) - 1]
    assert cut.state == "new" and cut.updated_at == NOW
    # The rows no pass reached kept their place.
    assert all(r.updated_at < NOW for r in rows if r.id not in first_read + clock.read)


async def test_a_deferred_prepared_row_moves_behind_the_backlog(
    clock: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    _slow_rows(monkeypatch, clock, 0.0)

    async def _timed_out(_db: Any, _reader: Any, _deadline: Any) -> gate.ScenarioIndex:
        return gate.ScenarioIndex(note=store.SCENARIOS_TIMED_OUT)

    monkeypatch.setattr(store, "_bulk_scenarios", _timed_out)
    rows = [_row(n) for n in range(3)]
    counts = await store.recheck_new(_db(rows), now=NOW, batch=3, deadline=BUDGET)
    assert counts == {"deferred": 3}
    assert all(r.state == "new" and r.updated_at == NOW for r in rows)


async def test_rows_another_pass_defers_keep_their_place(
    clock: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Only the new-signal recheck rotates: the lookup retry and the parked recheck keep updated_at.
    _slow_rows(monkeypatch, clock, 30.0)
    rows = [_row(n) for n in range(3)]
    before = [r.updated_at for r in rows]
    counts = await store._decide_again(_db(rows), rows, now=NOW, isolate=True, deadline=BUDGET)
    assert counts["deferred"] == 3  # past the pass's own stop: nothing decided, nothing moved
    assert [r.updated_at for r in rows] == before


async def test_the_read_steps_of_one_row_stop_at_the_read_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = SimpleNamespace(t=0.0)
    steps: list[str] = []
    monkeypatch.setattr(time, "monotonic", lambda: clock.t)

    def _step(name: str, seconds: float) -> Any:
        async def _read(_db: Any, _row: Any, facts: Any, *_a: Any, **_kw: Any) -> Any:
            steps.append(name)
            clock.t += seconds
            return facts

        return _read

    monkeypatch.setattr(store, "_with_cve_software", _step("cve_software", 6.0))
    monkeypatch.setattr(store, "_with_threat_software", _step("threat_software", 6.0))
    monkeypatch.setattr(store, "_with_cve_fixes", _step("cve_fixes", 6.0))
    monkeypatch.setattr(store, "_with_cve_scores", _step("cve_scores", 6.0))
    facts = _facts()
    with ctem_cve_software.read_deadline(10.0):
        assert await store._with_remote_software(None, _row(0), facts, None, None) is facts  # type: ignore[arg-type]
    assert steps == ["cve_software", "threat_software"]
    steps.clear()
    clock.t = 0.0
    await store._with_remote_software(None, _row(0), facts, None, None)  # type: ignore[arg-type]
    assert steps == ["cve_software", "threat_software", "cve_fixes", "cve_scores"]


# ── #4409 reopen: the resolves of the prefetch, the decisions of a stopped pass ──


async def test_a_prefetch_resolve_ends_by_the_read_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    # On 0c0bd5c the prefetch still ran 22-23 s of a 15 s bound: the HTTP reads were bounded, the
    # CPU-bound resolves around them (a worker thread, seconds each on a large profile) were not.
    def _slow_resolve(*_a: Any, **_kw: Any) -> gate.Resolution:
        time.sleep(0.5)
        return gate.Resolution()

    monkeypatch.setattr(gate, "resolve", _slow_resolve)
    started = time.monotonic()
    with ctem_cve_software.read_deadline(started + 0.05), pytest.raises(store.ReadDeadlinePassedError):
        await store.resolve_off_loop(None, _facts(), None)
    assert time.monotonic() - started < 0.4
    with ctem_cve_software.read_deadline(time.monotonic() - 1), pytest.raises(store.ReadDeadlinePassedError):
        await store.resolve_off_loop(None, _facts(), None)
    # Outside a bulk prefetch (the record-time gate) the resolve is never cut.
    assert isinstance(await store.resolve_off_loop(None, _facts(), None), gate.Resolution)


async def test_a_row_whose_resolve_meets_the_deadline_is_not_prepared(
    clock: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _remote(_db: Any, row: Any, *_a: Any, **_kw: Any) -> None:
        clock.read.append(row.id)
        clock.t += 6.0
        if len(clock.read) == 3:
            raise store.ReadDeadlinePassedError

    monkeypatch.setattr(store, "_with_remote_software", _remote)
    rows = [_row(n) for n in range(10)]
    prepared = await store.prepare_cve_reads(_db(rows), rows, deadline=15.0)
    assert prepared == 2 and clock.read == ["row-000", "row-001", "row-002"]


async def test_a_decision_without_a_cached_read_never_resolves(monkeypatch: pytest.MonkeyPatch) -> None:
    # The decision step (remote=False) looked the cache up only after up to three resolves per row.
    async def _never(*_a: Any, **_kw: Any) -> gate.Resolution:
        raise AssertionError("resolved with nothing read for this row")

    monkeypatch.setattr(store, "resolve_off_loop", _never)
    monkeypatch.setattr(store, "scenario_reader", lambda _row, _fallback: None)
    db = _db([])
    facts = _facts()
    assert await store._with_cve_software(db, _row(0), facts, None, None, remote=False) is facts
    assert await store._with_threat_software(db, _row(0), facts, None, None, remote=False) is facts
    assert await store._with_cve_fixes(db, _row(0), facts, None, None, remote=False) is facts


async def test_the_recheck_commits_its_decisions_as_it_goes(
    clock: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A pass stopped at its own limit rolled the whole batch back and reported 0 decided: the
    # decisions are now committed every DECIDE_CHECKPOINT_ROWS rows and counted in the progress.
    _slow_rows(monkeypatch, clock, 0.0)
    monkeypatch.setattr(store, "DECIDE_CHECKPOINT_ROWS", 3)
    seen: list[dict[str, int]] = []
    progress = store.LookupRetryProgress(selected=4, committed={"discarded": 4})  # an earlier batch
    rows = [_row(n) for n in range(8)]
    db = _db(rows)
    real_commit = db.commit

    async def _commit() -> None:
        await real_commit()
        seen.append(dict(progress.committed))

    db.commit = _commit  # type: ignore[method-assign]
    counts = await store.recheck_new(db, now=NOW, batch=8, deadline=BUDGET, progress=progress)
    assert counts == {"to_validate": 8}
    assert db.commits == 2
    # Each commit counts the rows decided before it, the earlier batches kept.
    assert progress.committed == {"discarded": 4, "to_validate": 6}
    assert progress.outcome() == {"discarded": 4, "to_validate": 6, "deferred": 2}


# ── #4409 second reopen: a stopped pass whose rows decide slowly, the batch after a pass that decided nothing ──


async def test_a_stopped_pass_with_a_slow_decide_still_commits_rows(
    clock: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    # On f0312d2: prefetch 14-15 s, then 10-12 s of decisions stopped by the pass before the tenth row:
    # nothing committed, deferred 500. Each decision now takes seconds: it is committed after its row.
    _slow_rows(monkeypatch, clock, 0.05)  # the prefetch spends its 15 s bound on 300 rows

    async def _slow_evaluate(_db: Any, row: Any, **_kw: Any) -> None:
        clock.t += 3.0
        clock.decided.append(row.id)
        row.state = "to_validate"
        row.updated_at = NOW

    monkeypatch.setattr(store, "evaluate", _slow_evaluate)
    progress = store.LookupRetryProgress()
    rows = [_row(n) for n in range(500)]
    db = _db(rows)
    counts = await store.recheck_new(db, now=NOW, batch=500, deadline=BUDGET, progress=progress)
    decided = counts.get("to_validate", 0)
    # #4524 slice 5: a 500-row batch keeps half the 20 s left for its decisions (decide_reserve), not 5 s:
    # the prefetch stops at 10 s and four slow rows are decided instead of two.
    assert decided == 4 and counts["deferred"] == 496
    # Before the second reopen nothing was committed below DECIDE_CHECKPOINT_ROWS rows: each slow row is now
    # committed after it, before the pass's own stop, and counted in the outcome a stopped pass reports.
    assert db.commits == 4
    assert progress.outcome() == {"to_validate": 4, "deferred": 496}


async def test_the_same_facts_are_resolved_once(monkeypatch: pytest.MonkeyPatch) -> None:
    # The decision step ran up to four resolves per row (seconds each on a production profile), the same
    # the prefetch had run: one resolve per profile, index and facts now serves them all.
    calls: list[str] = []

    def _resolve(_profile: Any, facts: Any, _assets: Any) -> gate.Resolution:
        calls.append(facts.subject_ref)
        time.sleep(0.05)
        return gate.Resolution()

    monkeypatch.setattr(gate, "resolve", _resolve)
    monkeypatch.setattr(store, "_RESOLVE_MEMO", store.OrderedDict())
    profile, assets = object(), object()
    facts = _facts()
    first = await store.resolve_off_loop(profile, facts, assets)
    for _ in range(3):
        assert await store.resolve_off_loop(profile, _facts(), assets) is first
    with ctem_cve_software.read_deadline(time.monotonic() + 5):
        assert await store.resolve_off_loop(profile, facts, assets) is first
    assert calls == ["CVE-2026-0001"]
    # Another profile or other facts resolve again.
    await store.resolve_off_loop(object(), facts, assets)
    other = gate.SignalFacts(**{**facts.__dict__, "subject_ref": "CVE-2026-0002"})
    await store.resolve_off_loop(profile, other, assets)
    assert calls == ["CVE-2026-0001", "CVE-2026-0001", "CVE-2026-0002"]


async def test_a_resolve_cut_by_the_deadline_serves_the_next_call(monkeypatch: pytest.MonkeyPatch) -> None:
    # The thread a deadline left behind is no orphan: the decision of the same row waits on it.
    calls: list[int] = []

    def _resolve(*_a: Any) -> gate.Resolution:
        calls.append(1)
        time.sleep(0.3)
        return gate.Resolution()

    monkeypatch.setattr(gate, "resolve", _resolve)
    monkeypatch.setattr(store, "_RESOLVE_MEMO", store.OrderedDict())
    profile, assets, facts = object(), object(), _facts()
    with ctem_cve_software.read_deadline(time.monotonic() + 0.05), pytest.raises(store.ReadDeadlinePassedError):
        await store.resolve_off_loop(profile, facts, assets)
    assert isinstance(await store.resolve_off_loop(profile, facts, assets), gate.Resolution)
    assert calls == [1]


def test_decide_takes_the_resolution_given() -> None:
    import inspect

    assert "resolution" in inspect.signature(gate.decide).parameters


def test_the_batch_after_a_pass_that_left_rows_undecided_is_smaller() -> None:
    full = store.RECHECK_NEW_BATCH
    assert store._adaptive_batch(500, None) == 500
    nothing = store.LookupRetryProgress(selected=500, committed={})
    assert store._adaptive_batch(500, nothing) == store.DECIDE_CHECKPOINT_ROWS
    some = store.LookupRetryProgress(selected=500, committed={"to_validate": 30, "deferred": 470})
    assert store._adaptive_batch(500, some) == 60
    every = store.LookupRetryProgress(selected=40, committed={"to_validate": 40})
    assert store._adaptive_batch(full, every) == full


async def test_drain_new_selects_fewer_rows_after_a_pass_that_decided_nothing(
    clock: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(store, "_previous_new_pass", store.LookupRetryProgress(selected=500, committed={}))
    _slow_rows(monkeypatch, clock, 0.0)
    rows = [_row(n) for n in range(100)]
    progress = store.LookupRetryProgress()
    await store.drain_new(_db(rows), now=NOW, batch=500, deadline=BUDGET, progress=progress, budget_seconds=0.0)
    assert progress.selected == store.DECIDE_CHECKPOINT_ROWS
    # Its own outcome sizes the next pass: all decided, twice its batch (#4524: never straight back to 500).
    assert store._previous_new_pass is progress
    assert progress.batch == store.DECIDE_CHECKPOINT_ROWS
    assert store._adaptive_batch(500, progress) == 2 * store.DECIDE_CHECKPOINT_ROWS
