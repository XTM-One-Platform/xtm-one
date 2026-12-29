# SPDX-License-Identifier: Apache-2.0

"""#6010 reopen: on builds carrying #6015 the lookup retry still decided one row a run on a production platform.

The bulk CVE read always timed out at its 3 s cap (answered reads took 3.0-4.5 s), and the threat and fix prefetch
charged its 4-6 s of concurrent OpenCTI reads to its rows as CPU seconds, so ``prefetch_row_bound`` gave one row;
every row behind it read its threat one by one (4-6 s each) and the read window ended at index 1. Now the bulk
CVE cap follows the answered reads (never under 5 s), the prefetch's read seconds are taken off its cost per row,
and the selection walks an index on ``(state, updated_at)``.
"""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace
from typing import Any

import pytest

from app.services.ctem.assets import cve_software as ctem_cve_software
from app.services.ctem.scoping import scope_gate as gate
from app.services.ctem.scoping import scope_gate_store as store
from tests.test_ctem_lookup_retry_select_bound_6010 import NOW, _Db, _decided, _facts, _row, _run

#: The issue's profile: one OpenCTI read of a row takes this long (threat software, then fixes).
ROW_READ_SECONDS = 4.5
#: The bulk CVE read answers in this long (3.0-4.5 s on the production platform).
BULK_CVE_SECONDS = 4.0


def _slow_opencti(monkeypatch: pytest.MonkeyPatch) -> dict[str, int]:
    """The issue's platform: every OpenCTI read takes seconds; a resolve is cheap (0.05 s)."""
    profile = SimpleNamespace(name="large")
    taken = {"bulk": 0, "bulk_answered": 0, "row_reads": 0, "one_by_one": 0}

    async def _profile(*_a: Any, **_kw: Any) -> Any:
        return profile

    async def _none(*_a: Any, **_kw: Any) -> None:
        return None

    async def _scenarios(_db: Any, *, user_id: Any, **_kw: Any) -> gate.ScenarioIndex:
        return gate.ScenarioIndex()

    async def _as_is(_db: Any, _row: Any, facts: Any, *_a: Any, **_kw: Any) -> Any:
        return facts

    async def _row_read(db: Any, row: Any, facts: Any, *_a: Any, **_kw: Any) -> Any:
        # A row whose threat software the bulk prefetch seeded reads it from the cache; the others read it
        # one by one from OpenCTI, ending by their row deadline.
        if store._session_hit(db, ("threat_software", "reader", facts.source_external_id)) is None:
            taken["one_by_one"] += 1
            timeout = ctem_cve_software.read_timeout() or 0.0
            await asyncio.sleep(min(ROW_READ_SECONDS, timeout))
        return facts

    async def _bulk_cves(_db: Any, _reader: Any, cves: list[str], *, stats: dict[str, float], **_kw: Any) -> Any:
        taken["bulk"] += 1
        timeout = ctem_cve_software.read_timeout() or 0.0
        if timeout < BULK_CVE_SECONDS:
            await asyncio.sleep(timeout)
            stats["bulk_timeouts"] = stats.get("bulk_timeouts", 0.0) + 1
            return {}, ctem_cve_software.LOOKUP_FAILED
        await asyncio.sleep(BULK_CVE_SECONDS)
        taken["bulk_answered"] += 1
        stats["bulk_cves_answered"] = stats.get("bulk_cves_answered", 0.0) + len(cves)
        return {c: (["software"], []) for c in cves}, ctem_cve_software.LOOKUP_READ

    async def _reads(_db: Any, _reader: Any, reads: dict[Any, Any], **_kw: Any) -> dict[Any, Any]:
        # One access, every read concurrent: the whole round answers in about one read's seconds.
        taken["row_reads"] += len(reads)
        timeout = ctem_cve_software.read_timeout() or 0.0
        if timeout < ROW_READ_SECONDS:
            await asyncio.sleep(timeout)
            return {}
        await asyncio.sleep(ROW_READ_SECONDS)
        return {key: ["software"] for key in reads}

    def _resolve(_profile: Any, _facts: Any, _assets: Any) -> gate.Resolution:
        time.sleep(0.05)
        return gate.Resolution()

    async def _evaluate(_db: Any, row: Any, *, profile: Any, primary_assets: Any, **_kw: Any) -> None:
        row.decision = {**row.decision, "incomplete": None, "lookup_attempts": row.decision["lookup_attempts"] + 1}
        row.updated_at = NOW
        _db.decided.append(row.id)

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
    monkeypatch.setattr(ctem_cve_software, "cves_bulk", _bulk_cves)
    monkeypatch.setattr(ctem_cve_software, "reads_with_access", _reads)
    monkeypatch.setattr(gate, "resolve", _resolve)
    monkeypatch.setattr(store, "evaluate", _evaluate)
    store._RESOLVE_MEMO.clear()
    return taken


async def test_issue_profile_slow_reads_budget_20s_batch_500_decides_five_rows(monkeypatch: pytest.MonkeyPatch) -> None:
    # The acceptance profile of the reopen: a row's reads take 4-5 s, the bulk CVE read answers in 4 s,
    # a selection of ~1 s, budget 20 s, batch 500 (before: rows_prepared 1, rows_decided 1 on every run).
    rows = [_row(n) for n in range(500)]
    db = _Db(rows, select_seconds=1.0)
    taken = _slow_opencti(monkeypatch)

    counts, phases, spent = await _run(db, 20.0)
    decided = _decided(counts)
    print(  # noqa: T201 - the figures quoted in the PR body
        f"#6010 reopen lookup_retry (500 rows, reads 4.5 s, bulk CVE 4 s, 20 s): decided={decided} "
        f"rows_bulk={phases.get('rows_bulk')} rows_prepared={phases.get('rows_prepared')} "
        f"bulk_cap={phases.get('bulk_cap')} bulk_cves_answered={phases.get('bulk_cves_answered')} "
        f"one_by_one={taken['one_by_one']} run={spent:.2f}s"
    )
    # The bulk CVE read answers inside its cap (it timed out at 3 s on every run before).
    assert taken["bulk_answered"] >= 1 and phases.get("bulk_cves_answered", 0) > 0
    assert phases.get("bulk_cap", 0) >= store.BULK_READ_SECONDS_FLOOR
    assert phases["rows_prepared"] >= 5
    assert decided >= 5 and phases["rows_decided"] == decided
    assert spent < 25.0


def test_the_bulk_cve_cap_follows_the_answered_reads() -> None:
    assert store.bulk_read_cap() == store.BULK_READ_SECONDS_FLOOR  # nothing measured yet
    store._note_bulk_answered(4.5)
    assert store.bulk_read_cap() == pytest.approx(4.5 * store.BULK_READ_MARGIN)
    for _ in range(store.BULK_READ_ANSWERED_KEPT):
        store._note_bulk_answered(30.0)
    assert store.bulk_read_cap() == store.BULK_READ_SECONDS_CEIL
    for _ in range(store.BULK_READ_ANSWERED_KEPT):
        store._note_bulk_answered(1.0)
    assert store.bulk_read_cap() == store.BULK_READ_SECONDS_FLOOR


def test_read_seconds_are_never_charged_to_the_rows_as_cpu() -> None:
    # Before: a 5.5 s prefetch of 4 rows whose reads took 5 s cost 2.25 s a row, the next bound was 1 row.
    store._measure_prefetch(4, 5.5, cut=False, io_seconds=5.0)
    assert store._prefetch_row_cost[0] == pytest.approx(store.PREFETCH_ROW_SECONDS)
    # A prefetch its window cut while waiting on its reads keeps the cost known instead of doubling it.
    store._measure_prefetch(6, 7.0, cut=True, io_seconds=6.5)
    assert store._prefetch_row_cost[0] == pytest.approx(store.PREFETCH_ROW_SECONDS)
    # A cut spent on its resolves still doubles it.
    store._measure_prefetch(6, 7.0, cut=True, io_seconds=1.0)
    assert store._prefetch_row_cost[0] == pytest.approx(2 * store.PREFETCH_ROW_SECONDS)


def test_a_prefetch_waiting_on_its_reads_keeps_the_bound_off_one_row() -> None:
    # The production figures: 1-row prefetches of 5-6 s, all of it OpenCTI reads; the bound stays at 7 rows.
    for _ in range(4):
        store._measure_prefetch(1, 5.5, cut=False, io_seconds=5.2)
        store._measure_prefetch(1, 6.0, cut=True, io_seconds=5.9)
    assert store.prefetch_row_bound(25, time.monotonic() + 10.0) == 7


def test_the_selection_index_is_declared_on_the_model() -> None:
    from app.models.ctem_signal import CtemSignal

    indexes = CtemSignal.__table__.indexes  # type: ignore[attr-defined]
    columns = {index.name: [c.name for c in index.columns] for index in indexes}
    assert columns["ix_ctem_signals_state_updated"] == ["state", "updated_at"]
