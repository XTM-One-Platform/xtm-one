# SPDX-License-Identifier: Apache-2.0

"""#5988: the lookup retry still decided 0 rows a run after #5972 on a large organization profile.

Its bulk threat and fix prefetch ran a CPU-bound resolve (~1 s on a large profile) for every row of the
chunk on the two-place CPU lane; the window cut the prefetch with nothing seeded, the resolves stayed
queued, the per-row loop prepared one row, and that row's decision waited behind them until its 4 s cut
(``slowest_row`` 4.9-7.1 s, ``rows_prepared 1``, ``deferred 500``). Now the prefetch takes only the head
rows its window can resolve (measured cost per row), a decision names its lane wait and the part a cut
left unfinished, a row the decision bound cut is charged and rotated when the call decided nothing, and
the phases report ``rows_decided``.
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from app.services.ctem.assets import cve_software as ctem_cve_software
from app.services.ctem.core import cpu_lanes
from app.services.ctem.core.cpu_lanes import EVALUATE_TIMINGS
from app.services.ctem.scoping import scope_gate as gate
from app.services.ctem.scoping import scope_gate_store as store

NOW = datetime(2026, 12, 16, 20, 0, tzinfo=UTC)


def _facts(n: int) -> gate.SignalFacts:
    return gate.SignalFacts(
        trigger_path="threat_targets_asset",
        lens="world",
        subject_kind="threat",
        subject_ref=f"intrusion-set--{n:04d}",
        source_provider="opencti",
        source_external_id=f"threat-{n:04d}",
        evidence={"stix_type": "intrusion-set"},
    )


def _row(n: int) -> Any:
    return SimpleNamespace(
        id=f"row-{n}",
        n=n,
        organization_id="org",
        state="to_validate",
        decision={"incomplete": True, "reason_code": "subject_unresolved", "lookup_attempts": 1},
        updated_at=NOW - timedelta(hours=1, seconds=-n),
        gate_attempted_at=None,
        recorded_by=None,
    )


@pytest.fixture(autouse=True)
def _no_old_rule_discard(monkeypatch: pytest.MonkeyPatch) -> None:
    """The session double answers every statement with its held rows: no discard of an older rule is looked for."""
    monkeypatch.setattr(store, "_old_rule_discards_rest", [float("inf")])


class _Nested:
    async def __aenter__(self) -> _Nested:
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False


class _Db:
    """A session double: the selection answers the due rows oldest first; commits are counted."""

    def __init__(self, rows: list[Any]) -> None:
        self.rows = rows
        self.info: dict[str, Any] = {}
        self.commits = 0
        self.decided: list[str] = []

    async def execute(self, _statement: Any) -> Any:
        due = [r for r in self.rows if r.decision.get("incomplete")]
        return SimpleNamespace(scalars=lambda: iter(sorted(due, key=lambda r: r.updated_at)))

    def begin_nested(self) -> _Nested:
        return _Nested()

    def in_nested_transaction(self) -> bool:
        return False

    async def commit(self) -> None:
        self.commits += 1


@pytest.fixture(autouse=True)
def _fresh_process_state(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(store, "_prefetch_row_cost", [None])
    store._RESOLVE_MEMO.clear()


def _large_profile(monkeypatch: pytest.MonkeyPatch, db: _Db, resolve_seconds: float) -> None:
    """A large organization profile: every cold resolve holds a place of the CPU lane *resolve_seconds*."""
    profile = SimpleNamespace(name="large")

    async def _profile(*_a: Any, **_kw: Any) -> Any:
        return profile

    async def _none(*_a: Any, **_kw: Any) -> None:
        return None

    async def _scenarios(_db: Any, *, user_id: Any, **_kw: Any) -> gate.ScenarioIndex:
        return gate.ScenarioIndex()

    async def _as_is(_db: Any, _row: Any, facts: Any, *_a: Any, **_kw: Any) -> Any:
        return facts

    async def _row_read(_db: Any, row: Any, facts: Any, *_a: Any, **_kw: Any) -> Any:
        # The row's own OpenCTI read adds its CVE software: the facts the decision resolves differ from
        # the ones the bulk prefetch resolved, so the row's resolve is a cold one, as on production.
        return replace(facts, cve_software=(f"software-{row.n}",))

    async def _no_cves(*_a: Any, **_kw: Any) -> int:
        return 0

    async def _no_answer(*_a: Any, **_kw: Any) -> dict[Any, Any]:
        return {}

    def _resolve(_profile: Any, _facts: Any, _assets: Any) -> gate.Resolution:
        time.sleep(resolve_seconds)  # CPU-bound on a large profile: it holds its lane place
        return gate.Resolution()

    async def _evaluate(_db: Any, row: Any, *, profile: Any, primary_assets: Any, **_kw: Any) -> None:
        # The decision runs the row's resolve on its read facts (a memo hit once its prefetch ran it).
        read = await store._with_remote_software(_db, row, store.facts_of(row), profile, primary_assets)
        await store.resolve_off_loop(profile, read, primary_assets)
        row.decision = {**row.decision, "incomplete": None, "lookup_attempts": row.decision["lookup_attempts"] + 1}
        row.updated_at = NOW + timedelta(seconds=len(db.decided) + 1)
        db.decided.append(row.id)

    monkeypatch.setattr(store, "_profile", _profile)
    monkeypatch.setattr(store, "_primary_assets", _none)
    monkeypatch.setattr(store, "default_scenario_reader", _none)
    monkeypatch.setattr(store, "read_scenarios", _scenarios)
    monkeypatch.setattr(store, "scenario_reader", lambda _row, _fallback: "reader")
    monkeypatch.setattr(store, "facts_of", lambda row: _facts(row.n))
    monkeypatch.setattr(store, "threat_opencti_id", lambda facts: facts.source_external_id)
    monkeypatch.setattr(store, "_with_remote_software", _row_read)
    monkeypatch.setattr(store, "_with_cve_software", _as_is)
    monkeypatch.setattr(store, "_with_threat_software", _as_is)
    monkeypatch.setattr(store, "_prefetch_cves_bulk", _no_cves)
    monkeypatch.setattr(ctem_cve_software, "reads_with_access", _no_answer)
    monkeypatch.setattr(gate, "resolve", _resolve)
    monkeypatch.setattr(store, "evaluate", _evaluate)


async def _run(db: _Db, budget: float) -> tuple[dict[str, int], dict[str, float], float]:
    progress = store.LookupRetryProgress()
    started = time.monotonic()
    run = store.recheck_lookup_failed(db, now=NOW, batch=500, deadline=time.monotonic() + budget, progress=progress)  # type: ignore[arg-type]
    counts = await asyncio.wait_for(run, timeout=budget + 10)
    return counts, progress.phases, time.monotonic() - started


def _decided(counts: dict[str, int]) -> int:
    return sum(n for state, n in counts.items() if state not in ("deferred", "failed"))


async def test_issue_profile_500_rows_resolve_1s_budget_20s_decides_rows(monkeypatch: pytest.MonkeyPatch) -> None:
    # The issue's acceptance profile. Before: rows_prepared 1, 0 decided, slowest_row 4.9-7.1 s (production).
    rows = [_row(n) for n in range(500)]
    db = _Db(rows)
    _large_profile(monkeypatch, db, resolve_seconds=1.0)

    counts, phases, spent = await _run(db, 20.0)
    decided = _decided(counts)
    print(  # noqa: T201 - the figures quoted in the PR body
        f"#5988 lookup_retry (500 rows, resolve 1 s, 20 s): decided={decided} deferred={counts.get('deferred', 0)} "
        f"rows_prepared={phases.get('rows_prepared')} rows_decided={phases.get('rows_decided')} "
        f"rows_bulk={phases.get('rows_bulk')} prefetch={phases.get('prefetch')}s decide={phases.get('decide')}s "
        f"slowest_row={phases.get('slowest_row')}s run={spent:.2f}s"
    )
    assert decided >= 5 and phases["rows_decided"] == decided
    assert phases["rows_prepared"] > 1
    # The bulk prefetch took the head rows its window could resolve, never the 25 of the chunk.
    assert 1 <= phases["rows_bulk"] < 25
    assert spent < 25.0


async def test_consecutive_runs_shrink_the_backlog(monkeypatch: pytest.MonkeyPatch) -> None:
    # The same shape at half scale (resolve 0.5 s, budget 10 s), two runs back to back.
    rows = [_row(n) for n in range(500)]
    db = _Db(rows)
    _large_profile(monkeypatch, db, resolve_seconds=0.5)

    backlog = [sum(1 for r in rows if r.decision.get("incomplete"))]
    for _ in range(2):
        counts, phases, _spent = await _run(db, 10.0)
        assert _decided(counts) >= 5 and phases["rows_prepared"] > 1
        backlog.append(sum(1 for r in rows if r.decision.get("incomplete")))
    assert backlog[0] > backlog[1] > backlog[2]
    # The second run measured the cost per row the first one took.
    assert store._prefetch_row_cost[0] is not None


def test_the_prefetch_bound_follows_the_window_and_the_measured_cost(monkeypatch: pytest.MonkeyPatch) -> None:
    deadline = time.monotonic() + 10.0
    # 10 s left: half for the bulk read, a quarter of it kept as margin, two lane places, 1 s a row.
    assert store.prefetch_row_bound(25, deadline) == 7
    assert store.prefetch_row_bound(3, deadline) == 3
    assert store.prefetch_row_bound(25, None) == 25
    assert store.prefetch_row_bound(25, time.monotonic() - 1) == 1  # the head row, whatever the clock
    store._measure_prefetch(14, 3.75, cut=True)  # cut by its window: the cost known at least doubles
    assert store._prefetch_row_cost[0] == pytest.approx(2.0)
    assert store.prefetch_row_bound(25, time.monotonic() + 10.0) == 3
    store._measure_prefetch(4, 2.0, cut=False)  # 4 rows in 2 s on 2 places: 1 s a row, averaged with 2 s
    assert store._prefetch_row_cost[0] == pytest.approx(1.5)


def test_a_cheap_prefetch_never_collapses_the_cost_per_row() -> None:
    # Review of #5991: prefetches that answered fast (little to resolve) must not shrink the estimate toward
    # zero, or the next large profile gets the whole chunk again and its window cuts it with nothing seeded.
    for _ in range(10):
        store._measure_prefetch(25, 0.01, cut=False)
    assert store._prefetch_row_cost[0] == pytest.approx(store.PREFETCH_ROW_SECONDS)
    assert store.prefetch_row_bound(25, time.monotonic() + 10.0) == 7


def _slow_rows(monkeypatch: pytest.MonkeyPatch, db: _Db, slow: set[str]) -> None:
    async def _none(*_a: Any, **_kw: Any) -> None:
        return None

    async def _scenarios(_db: Any, *, user_id: Any, **_kw: Any) -> gate.ScenarioIndex:
        return gate.ScenarioIndex()

    async def _as_is(_db: Any, _row: Any, facts: Any, *_a: Any, **_kw: Any) -> Any:
        return facts

    async def _evaluate(_db: Any, row: Any, **_kw: Any) -> None:
        if row.id in slow:
            await asyncio.sleep(30)
        row.decision = {**row.decision, "incomplete": None}
        db.decided.append(row.id)

    monkeypatch.setattr(store, "_profile", _none)
    monkeypatch.setattr(store, "_primary_assets", _none)
    monkeypatch.setattr(store, "default_scenario_reader", _none)
    monkeypatch.setattr(store, "read_scenarios", _scenarios)
    monkeypatch.setattr(store, "scenario_reader", lambda _row, _fallback: None)
    monkeypatch.setattr(store, "facts_of", lambda row: _facts(row.n))
    monkeypatch.setattr(store, "_with_remote_software", _as_is)
    monkeypatch.setattr(store, "evaluate", _evaluate)
    # The row limit is longer than the pass: only the decision bound cuts.
    monkeypatch.setattr(store, "LOOKUP_RETRY_ROW_SECONDS", 30.0)
    monkeypatch.setattr(store, "DECIDE_FLOOR_SECONDS", 0.1)
    monkeypatch.setattr(store, "DECIDE_RESERVE_SECONDS", 0.1)


async def test_a_row_the_bound_cut_after_a_real_try_is_rotated_when_nothing_was_decided(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rows = [_row(n) for n in range(3)]
    head = rows[0]
    db = _Db(rows)
    _slow_rows(monkeypatch, db, {head.id})

    counts, phases, _spent = await _run(db, 2.0)
    assert counts.get("deferred") == 3 and db.decided == [] and phases["rows_decided"] == 0
    # Charged and rotated: the next run starts on the rows behind it.
    assert head.decision["lookup_attempts"] == 2 and head.decision["lookup_cut_at"] == NOW.isoformat()
    assert head.updated_at == NOW
    # The cut row's timings name the part no step finished, so its slowest_row_* adds up.
    assert phases["slowest_row_unfinished"] > 1.0


async def test_a_bound_cut_keeps_its_place_when_the_call_decided_rows(monkeypatch: pytest.MonkeyPatch) -> None:
    rows = [_row(n) for n in range(3)]
    tail = rows[2]
    db = _Db(rows)
    _slow_rows(monkeypatch, db, {tail.id})
    before, stamp = dict(tail.decision), tail.updated_at

    counts, phases, _spent = await _run(db, 2.0)
    assert db.decided == ["row-0", "row-1"] and phases["rows_decided"] == 2 and counts.get("deferred") == 1
    assert tail.decision == before and tail.updated_at == stamp


async def test_a_decision_names_its_wait_for_the_cpu_lane() -> None:
    timings: dict[str, float] = {}
    token = EVALUATE_TIMINGS.set(timings)
    try:
        await cpu_lanes.run_in_cpu_lane(lambda: None)
    finally:
        EVALUATE_TIMINGS.reset(token)
    assert "lane_wait" in timings
