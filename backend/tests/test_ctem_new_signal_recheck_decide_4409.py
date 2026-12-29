# SPDX-License-Identifier: Apache-2.0

"""#4409 third reopen: on b521554 each ``new_signal_recheck`` run decided 0-1 of 10 prepared rows.

``prefetch`` ~14.9 s, then ``decide`` ~10.3 s with ``scenarios`` 0.0 and ``gate_reads`` 0.03: the time of a
row's decision went to a cold resolve. The prefetch resolves the facts before the CVE scores are read;
the decision resolves the facts with the scores and lookup notes on them, and the resolve memo was keyed
on the whole facts, so it missed every time and ran the seconds-long resolve again. Now:

- the resolve memo is keyed on the facts the resolve reads (:func:`store.resolve_facts`);
- the prefetch starts the resolve of the facts it read (a fixed version included) inside its own bound;
- the outcome names the rows the decision step got and the slowest row's seconds by step.
"""

from __future__ import annotations

import time
from collections import OrderedDict
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from app.services.ctem.core.cpu_lanes import EVALUATE_TIMINGS
from app.services.ctem.scoping import scope_gate as gate
from app.services.ctem.scoping import scope_gate_store as store

NOW = datetime(2026, 12, 9, 8, 0, tzinfo=UTC)
BUDGET = 20.0


def _facts() -> gate.SignalFacts:
    return gate.SignalFacts(
        trigger_path="new_vulnerability",
        lens="world",
        subject_kind="vulnerability",
        subject_ref="CVE-2026-0001",
        source_provider="opencti",
        evidence={"cve": "CVE-2026-0001"},
    )


def _row(n: int) -> Any:
    return SimpleNamespace(
        id=f"row-{n:03d}",
        organization_id="org",
        state="new",
        decision=None,
        updated_at=NOW - timedelta(hours=2, seconds=-n),
        recorded_by=None,
        # #6334: the real CtemSignal shape: source_provider and lens are NOT NULL, read by the lens re-settle.
        source_provider="opencti",
        lens="world",
        evidence={"cve": "CVE-2026-0001"},
    )


class _Nested:
    async def __aenter__(self) -> _Nested:
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False


class _Backlog:
    def __init__(self, rows: list[Any]) -> None:
        self.rows = rows
        self.info: dict[str, Any] = {}
        self.commits = 0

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
        self.commits += 1


def _db(rows: list[Any]) -> Any:
    """The backlog double, typed as the session the store takes."""
    return _Backlog(rows)


def test_the_resolve_key_leaves_out_what_the_resolve_never_reads() -> None:
    facts = _facts()
    decided = replace(
        facts,
        cve_cvss=9.8,
        cve_epss=0.4,
        cve_kev=True,
        cve_cvss_source="opencti",
        cve_epss_source="opencti",
        score_lookup="read",
        opencrq_score_lookup="read",
        cve_lookup="read",
        threat_lookup="read",
        fix_lookup="read",
        repositories_left_out=("fork",),
    )
    assert store.resolve_facts(decided) == facts
    assert store.resolve_facts(facts) is facts
    # What the resolve reads stays in the key: a read software or fixed version is another resolve.
    for changed in (
        replace(facts, cve_software=("openssl",)),
        replace(facts, threat_software=("nginx",)),
        replace(facts, cve_fixes=("1.2.3",), cve_fix_source=gate.FIX_SOURCE_REMEDIATES),
    ):
        assert store.resolve_facts(changed) == changed != facts


async def test_the_decision_reuses_the_resolve_its_prefetch_ran(monkeypatch: pytest.MonkeyPatch) -> None:
    # On b521554 the decision's facts carried the scores read after the prefetch's resolve: a cold resolve per row.
    calls: list[str] = []

    def _resolve(_profile: Any, facts: Any, _assets: Any) -> gate.Resolution:
        calls.append(facts.subject_ref)
        assert facts.cve_cvss is None and not facts.score_lookup
        time.sleep(0.05)
        return gate.Resolution()

    monkeypatch.setattr(gate, "resolve", _resolve)
    monkeypatch.setattr(store, "_RESOLVE_MEMO", OrderedDict())
    profile, assets = object(), object()
    first = await store.resolve_off_loop(profile, _facts(), assets)
    scored = replace(_facts(), cve_cvss=9.8, cve_kev=True, score_lookup="read", cve_lookup="read")
    assert await store.resolve_off_loop(profile, scored, assets) is first
    assert calls == ["CVE-2026-0001"]


async def test_the_prefetch_starts_the_resolve_of_the_facts_it_read(monkeypatch: pytest.MonkeyPatch) -> None:
    # A fixed version read in the prefetch changes the facts the decision resolves: that resolve runs in the
    # prefetch, inside its bound, never first in the decision step.
    read = replace(_facts(), cve_fixes=("1.2.3",), cve_fix_source=gate.FIX_SOURCE_REMEDIATES, fix_lookup="read")
    resolved: list[gate.SignalFacts] = []

    async def _remote(*_a: Any, **_kw: Any) -> gate.SignalFacts:
        return read

    async def _resolve(_profile: Any, facts: gate.SignalFacts, _assets: Any) -> gate.Resolution:
        resolved.append(facts)
        return gate.Resolution()

    async def _none(*_a: Any, **_kw: Any) -> None:
        return None

    monkeypatch.setattr(store, "_with_remote_software", _remote)
    monkeypatch.setattr(store, "resolve_off_loop", _resolve)
    monkeypatch.setattr(store, "facts_of", lambda _row: _facts())
    monkeypatch.setattr(store, "_profile", _none)
    monkeypatch.setattr(store, "_primary_assets", _none)
    prepared = await store.prepare_cve_reads(_db([]), [_row(0)], release=False, deadline=time.monotonic() + 5)
    assert prepared == 1
    assert resolved == [read]


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """A fake monotonic clock; the profile, link index and OpenCRQ reads answer at once."""
    now = SimpleNamespace(t=0.0, decided=[])

    async def _none(*_a: Any, **_kw: Any) -> None:
        return None

    async def _scenarios(_db: Any, *, user_id: Any, timeout: float | None = None) -> gate.ScenarioIndex:
        return gate.ScenarioIndex()

    monkeypatch.setattr(time, "monotonic", lambda: now.t)
    monkeypatch.setattr(store, "_profile", _none)
    monkeypatch.setattr(store, "_primary_assets", _none)
    monkeypatch.setattr(store, "default_scenario_reader", _none)
    monkeypatch.setattr(store, "read_scenarios", _scenarios)
    monkeypatch.setattr(store, "scenario_reader", lambda _row, _fallback: None)
    monkeypatch.setattr(store, "facts_of", lambda _row: _facts())
    return now


async def test_slow_remote_reads_still_commit_rows_within_the_budget(
    clock: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The remote reads are slow (2 s a row): the prefetch spends its bound, the decisions are cheap once the
    # resolve is warm, and the pass commits rows inside budget + floor with the steps of its slowest row named.
    async def _remote(_db: Any, _row: Any, facts: Any, *_a: Any, **_kw: Any) -> Any:
        clock.t += 2.0
        return facts

    async def _evaluate(_db: Any, row: Any, **_kw: Any) -> None:
        timings = EVALUATE_TIMINGS.get()
        assert timings is not None
        seconds = 1.5 if row.id == "row-001" else 0.2
        clock.t += seconds
        timings["resolve"] = timings.get("resolve", 0.0) + seconds
        clock.decided.append(row.id)
        row.state = "to_validate"
        row.updated_at = NOW

    monkeypatch.setattr(store, "_with_remote_software", _remote)
    monkeypatch.setattr(store, "evaluate", _evaluate)
    progress = store.LookupRetryProgress()
    db = _db([_row(n) for n in range(10)])
    counts = await store.recheck_new(db, now=NOW, batch=10, deadline=BUDGET, progress=progress)
    decided = counts.get("to_validate", 0)
    assert decided > 0 and db.commits >= 1
    # What a pass stopped now would report: the rows committed at the checkpoints, never 0.
    assert 0 < progress.outcome().get("to_validate", 0) <= decided
    assert clock.t <= BUDGET + store.DECIDE_FLOOR_SECONDS
    phases = progress.phases
    assert decided <= phases["rows_prepared"] <= 10
    assert phases["slowest_row"] == 1.5
    assert phases["slowest_row_resolve"] == 1.5


async def test_evaluate_names_the_seconds_of_each_step(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = SimpleNamespace(t=0.0)
    monkeypatch.setattr(time, "monotonic", lambda: clock.t)

    async def _related(*_a: Any) -> list[Any]:
        clock.t += 0.5
        return []

    async def _resolve(*_a: Any) -> gate.Resolution:
        clock.t += 7.0
        return gate.Resolution()

    async def _same(_db: Any, _row: Any, facts: Any, *_a: Any, **_kw: Any) -> Any:
        return facts

    async def _scope(_db: Any, facts: Any) -> Any:
        return facts

    async def _held(*_a: Any) -> None:
        return None

    def _decide(*_a: Any, **_kw: Any) -> Any:
        return SimpleNamespace(record={}, state="to_validate")

    monkeypatch.setattr(store, "related_signals", _related)
    monkeypatch.setattr(store, "resolve_off_loop", _resolve)
    monkeypatch.setattr(store, "_with_remote_software", _same)
    monkeypatch.setattr(store, "_with_repository_scope", _scope)
    monkeypatch.setattr(store, "_drop_inventory_held", _held)
    monkeypatch.setattr(store, "facts_of", lambda _row: _facts())
    monkeypatch.setattr(gate, "decide", _decide)
    timings: dict[str, float] = {}
    row = _row(0)
    await store.evaluate(
        _db([]),
        row,
        profile=object(),
        scenarios=gate.ScenarioIndex(),
        primary_assets=object(),
        now=NOW,
        remote_reads=False,
        timings=timings,
    )
    assert timings["resolve"] == 7.0 and timings["related"] == 0.5
    # #6221: the open-case joins are a named step too; #6744: so is the read of the accepted risks; #7269: so is
    # the check of every inventory device.
    assert set(timings) == {"reads", "related", "resolve", "devices", "accepted", "decide", "inventory", "join"}
