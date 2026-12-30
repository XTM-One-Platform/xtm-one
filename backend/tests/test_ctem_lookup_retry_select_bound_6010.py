# SPDX-License-Identifier: Apache-2.0

"""#6010: the lookup retry still prepared one row a run after #5988 on a production platform.

About 7 s of every 20 s run went to the untimed 500-row selection, the bulk CVE read timed out in half of the
window left, and the bulk threat and fix prefetch was bounded to one row on every run: ``_measure_prefetch``
charged a 1-row prefetch's fixed round trip to its one row, times both CPU lane places, and a cut doubled it, so
the process-wide cost per row ratcheted up and the bound stayed at 1 (``rows_bulk 1``, ``rows_prepared 1``,
``rows_decided 1``, ``deferred 499``). Now the selection is a phase (``select``) bounded by the rows the last
run reached, the fixed round trip is taken off before the cost per row is measured, a 1-row prefetch is charged
one lane place, and a bulk read that keeps timing out is skipped on the next runs (``bulk_skipped``).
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
from app.services.ctem.scoping import scope_gate as gate
from app.services.ctem.scoping import scope_gate_store as store

NOW = datetime(2026, 12, 17, 8, 0, tzinfo=UTC)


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

    async def connected(_db: Any) -> bool:
        return True

    monkeypatch.setattr(ctem_cve_software, "opencti_connected", connected)


class _Nested:
    async def __aenter__(self) -> _Nested:
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False


class _Db:
    """A session double whose selection takes *select_seconds* plus *select_row_seconds* per row its LIMIT loads."""

    def __init__(self, rows: list[Any], select_seconds: float = 0.0, select_row_seconds: float = 0.0) -> None:
        self.rows = rows
        self.select_seconds = select_seconds
        self.select_row_seconds = select_row_seconds
        self.info: dict[str, Any] = {}
        self.limits: list[int] = []
        self.decided: list[str] = []

    async def execute(self, statement: Any) -> Any:
        limit = int(statement._limit)
        self.limits.append(limit)
        due = sorted((r for r in self.rows if r.decision.get("incomplete")), key=lambda r: r.updated_at)[:limit]
        await asyncio.sleep(self.select_seconds + self.select_row_seconds * limit)
        return SimpleNamespace(scalars=lambda: iter(due))

    def begin_nested(self) -> _Nested:
        return _Nested()

    def in_nested_transaction(self) -> bool:
        return False

    async def commit(self) -> None:
        return None


def _production(monkeypatch: pytest.MonkeyPatch, db: _Db, resolve_seconds: float) -> dict[str, int]:
    """The issue's platform: a large profile (cold resolves of *resolve_seconds*), a bulk CVE read that times out."""
    profile = SimpleNamespace(name="large")
    bulk_reads = {"taken": 0}

    async def _profile(*_a: Any, **_kw: Any) -> Any:
        return profile

    async def _none(*_a: Any, **_kw: Any) -> None:
        return None

    async def _scenarios(_db: Any, *, user_id: Any, **_kw: Any) -> gate.ScenarioIndex:
        return gate.ScenarioIndex()

    async def _as_is(_db: Any, _row: Any, facts: Any, *_a: Any, **_kw: Any) -> Any:
        return facts

    async def _row_read(_db: Any, row: Any, facts: Any, *_a: Any, **_kw: Any) -> Any:
        return replace(facts, cve_software=(f"software-{row.n}",))

    async def _timing_out(_db: Any, _reader: Any, _cves: list[str], *, stats: dict[str, float], **_kw: Any) -> Any:
        # OpenCTI never answers: the read runs to its window and times out, as on 5 of the issue's 9 runs.
        bulk_reads["taken"] += 1
        timeout = ctem_cve_software.read_timeout()
        if timeout:
            await asyncio.sleep(timeout)
        stats["bulk_timeouts"] = stats.get("bulk_timeouts", 0.0) + 1
        return {}, ctem_cve_software.LOOKUP_FAILED

    async def _no_answer(*_a: Any, **_kw: Any) -> dict[Any, Any]:
        return {}

    def _resolve(_profile: Any, _facts: Any, _assets: Any) -> gate.Resolution:
        time.sleep(resolve_seconds)
        return gate.Resolution()

    async def _evaluate(_db: Any, row: Any, *, profile: Any, primary_assets: Any, **_kw: Any) -> None:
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
    monkeypatch.setattr(store, "_needs_scores", lambda _profile, _facts: [])
    monkeypatch.setattr(gate, "matched_cve_ids", lambda facts: [f"CVE-2026-{facts.subject_ref[-4:]}"])
    monkeypatch.setattr(ctem_cve_software, "cves_bulk", _timing_out)
    monkeypatch.setattr(ctem_cve_software, "reads_with_access", _no_answer)
    monkeypatch.setattr(gate, "resolve", _resolve)
    monkeypatch.setattr(store, "evaluate", _evaluate)
    store._RESOLVE_MEMO.clear()
    return bulk_reads


async def _run(db: _Db, budget: float) -> tuple[dict[str, int], dict[str, float], float]:
    progress = store.LookupRetryProgress()
    started = time.monotonic()
    run = store.recheck_lookup_failed(db, now=NOW, batch=500, deadline=time.monotonic() + budget, progress=progress)  # type: ignore[arg-type]
    counts = await asyncio.wait_for(run, timeout=budget + 10)
    return counts, progress.phases, time.monotonic() - started


def _decided(counts: dict[str, int]) -> int:
    return sum(n for state, n in counts.items() if state not in ("deferred", "failed"))


async def test_issue_profile_after_a_one_row_prefetch_decides_rows(monkeypatch: pytest.MonkeyPatch) -> None:
    # The issue's acceptance profile: 500 lookup_failed rows, a ~7 s selection, a bulk CVE read that times out,
    # and a process whose cost per row was learned on a ~2 s prefetch of one row (before: rows_bulk 1,
    # rows_prepared 1, rows_decided 1 on every run).
    rows = [_row(n) for n in range(500)]
    # The selection loads its rows with their decisions: ~7 s for the 500 rows of a LIMIT 500, as on production.
    db = _Db(rows, select_seconds=0.5, select_row_seconds=0.013)
    _production(monkeypatch, db, resolve_seconds=1.0)
    store._measure_prefetch(1, 2.0, cut=False)
    store._measure_prefetch(1, 2.0, cut=True)

    counts, phases, spent = await _run(db, 20.0)
    decided = _decided(counts)
    print(  # noqa: T201 - the figures quoted in the PR body
        f"#6010 lookup_retry (500 rows, select 7 s, bulk read timing out, 20 s): decided={decided} "
        f"deferred={counts.get('deferred', 0)} select={phases.get('select')}s rows_bulk={phases.get('rows_bulk')} "
        f"rows_prepared={phases.get('rows_prepared')} rows_decided={phases.get('rows_decided')} "
        f"bulk_elapsed={phases.get('bulk_elapsed')}s prefetch={phases.get('prefetch')}s run={spent:.2f}s"
    )
    # The first run of the process selects four chunks, not the whole batch: 1.8 s instead of 7 s.
    assert db.limits == [4 * store.LOOKUP_RETRY_CHUNK]
    assert 1.0 < phases["select"] < 3.0 and phases["select_seconds"] == phases["select"]
    assert phases["rows_bulk"] > 1
    assert phases["rows_prepared"] >= 5
    assert decided >= 5 and phases["rows_decided"] == decided
    assert spent < 25.0


async def test_consecutive_runs_select_what_they_reach_and_shrink_the_backlog(monkeypatch: pytest.MonkeyPatch) -> None:
    # The same shape at half scale (selection 3.5 s for 500 rows, resolve 0.5 s, 10 s runs), three runs in a row.
    rows = [_row(n) for n in range(500)]
    db = _Db(rows, select_row_seconds=0.007)
    bulk = _production(monkeypatch, db, resolve_seconds=0.5)

    backlog = [sum(1 for r in rows if r.decision.get("incomplete"))]
    skipped = []
    for _ in range(3):
        counts, phases, _spent = await _run(db, 10.0)
        assert _decided(counts) >= 1 and phases["rows_decided"] == _decided(counts)
        skipped.append(phases.get("bulk_skipped", 0))
        backlog.append(sum(1 for r in rows if r.decision.get("incomplete")))
    assert backlog[0] > backlog[1] > backlog[2] > backlog[3]
    # Every run selected what a run reaches (four chunks first, then twice the last reach), never the whole batch.
    assert db.limits[0] == 4 * store.LOOKUP_RETRY_CHUNK and all(limit <= 100 for limit in db.limits)
    # The bulk read that timed out on the first run is skipped on the next one, and counted.
    assert bulk["taken"] < 3 and skipped[1] == 1


def test_a_one_row_prefetch_no_longer_ratchets_the_bound_to_one() -> None:
    # Before: a 1.9 s prefetch of one row cost 3.8 s a row, a cut doubled it, and the bound stayed at 1.
    store._measure_prefetch(1, 1.9, cut=False)
    store._measure_prefetch(1, 1.9, cut=True)
    assert store._prefetch_row_cost[0] == pytest.approx(store.PREFETCH_ROW_SECONDS)
    assert store.prefetch_row_bound(25, time.monotonic() + 8.0) > 1
    # A cut prefetch of several rows still doubles the cost; answered ones bring it back toward the floor.
    store._measure_prefetch(4, 6.0, cut=True)
    assert store._prefetch_row_cost[0] == pytest.approx(2.5)
    for _ in range(6):
        store._measure_prefetch(4, 2.0, cut=False)
    assert (store._prefetch_row_cost[0] or 0.0) < 1.1


def test_the_selection_follows_what_the_last_run_reached() -> None:
    assert store.lookup_retry_limit(500) == 100  # no run yet: four chunks
    store._note_lookup_reach(1)
    assert store.lookup_retry_limit(500) == 2 * store.LOOKUP_RETRY_CHUNK
    store._note_lookup_reach(60)
    assert store.lookup_retry_limit(500) == 125
    store._note_lookup_reach(400)
    assert store.lookup_retry_limit(500) == 500
    assert store.lookup_retry_limit(3) == 3


def test_a_timing_out_bulk_read_is_skipped_on_the_next_runs_then_tried_again() -> None:
    assert not store._bulk_read_run()
    store._note_bulk_read(timed_out=True)
    # The later chunks of the run that timed out skip it too.
    assert store._bulk_read_skipped()
    # The next run skips it on every chunk, and only one run is counted off (davidloiret, PR review).
    assert store._bulk_read_run() and all(store._bulk_read_skipped() for _ in range(5))
    assert not store._bulk_read_run() and not store._bulk_read_skipped()
    store._note_bulk_read(timed_out=True)  # the second timeout in a row: two runs skipped
    assert [store._bulk_read_run() for _ in range(3)] == [True, True, False]
    for _ in range(10):
        store._note_bulk_read(timed_out=True)
    assert sum(store._bulk_read_run() for _ in range(10)) == store.BULK_SKIP_RUNS_MAX
    store._note_bulk_read(timed_out=False)
    assert not store._bulk_read_skipped() and not store._bulk_read_run()
