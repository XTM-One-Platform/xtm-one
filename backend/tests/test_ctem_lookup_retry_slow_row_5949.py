# SPDX-License-Identifier: Apache-2.0

"""#5949: one slow row at the head of the lookup retry stalled the pass, 0 rows decided run after run.

The retry selects its rows oldest first and decided them without rotating the ones it reached but
left undecided: the row the deadline cut rolled back with its ``updated_at`` and ``lookup_attempts``
unchanged, so it headed the selection again on the next run. One row's decision is now cut at :data:`store.LOOKUP_RETRY_ROW_SECONDS` (or the decision bound),
the row rotated with its attempt counted, and the rows behind it are decided in the same run.
"""

from __future__ import annotations

import asyncio
import time
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from app.services.ctem.assets import cve_software as ctem_cve_software
from app.services.ctem.scoping import scope_gate as gate
from app.services.ctem.scoping import scope_gate_store as store

NOW = datetime(2026, 12, 16, 15, 0, tzinfo=UTC)


def _facts() -> gate.SignalFacts:
    return gate.SignalFacts(
        trigger_path="new_threat",
        lens="world",
        subject_kind="threat",
        subject_ref="report--1",
        subject_label="Metabase pre-auth RCE CVE-2023-38646",
        source_provider="opencti",
        evidence={"stix_type": "report"},
    )


def _row(n: int) -> Any:
    return SimpleNamespace(
        id=f"row-{n}",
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
    """A session double: the selection answers the rows oldest first, commits are counted."""

    def __init__(self, rows: list[Any]) -> None:
        self.rows = rows
        self.info: dict[str, Any] = {}
        self.commits = 0
        self.decided: list[str] = []

    async def execute(self, _statement: Any) -> Any:
        ordered = sorted(self.rows, key=lambda r: r.updated_at)
        return SimpleNamespace(scalars=lambda: iter(ordered))

    def begin_nested(self) -> _Nested:
        return _Nested()

    def in_nested_transaction(self) -> bool:
        return False

    async def commit(self) -> None:
        self.commits += 1


@pytest.fixture
def no_io(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _none(*_a: Any, **_kw: Any) -> None:
        return None

    async def _scenarios(_db: Any, *, user_id: Any, **_kw: Any) -> gate.ScenarioIndex:
        return gate.ScenarioIndex()

    async def _remote(_db: Any, _row: Any, facts: Any, *_a: Any, **_kw: Any) -> Any:
        return facts

    monkeypatch.setattr(store, "_profile", _none)
    monkeypatch.setattr(store, "_primary_assets", _none)
    monkeypatch.setattr(store, "default_scenario_reader", _none)
    monkeypatch.setattr(store, "read_scenarios", _scenarios)
    monkeypatch.setattr(store, "scenario_reader", lambda _row, _fallback: None)
    monkeypatch.setattr(store, "facts_of", lambda _row: _facts())
    monkeypatch.setattr(store, "_with_remote_software", _remote)
    monkeypatch.setattr(store, "LOOKUP_RETRY_ROW_SECONDS", 0.2)


def _deciding(db: _Db, slow: str, stamp: list[int]) -> Any:
    async def _evaluate(_db: Any, row: Any, **_kw: Any) -> None:
        if row.id == slow:
            await asyncio.sleep(30)  # far past the row's limit and the pass deadline
        stamp[0] += 1
        row.decision = {**row.decision, "lookup_attempts": row.decision["lookup_attempts"] + 1}
        row.updated_at = NOW + timedelta(seconds=stamp[0])
        db.decided.append(row.id)

    return _evaluate


async def test_a_slow_head_row_is_rotated_and_the_rows_behind_it_are_decided(
    no_io: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    rows = [_row(n) for n in range(50)]
    head = rows[0]
    db = _Db(rows)
    monkeypatch.setattr(store, "evaluate", _deciding(db, head.id, [0]))

    deadline = time.monotonic() + 10.0
    first = store.recheck_lookup_failed(db, now=NOW, batch=50, deadline=deadline)  # type: ignore[arg-type]
    counts = await asyncio.wait_for(first, timeout=8)
    # The head row was cut at its own limit, the 49 rows behind it decided in the same run.
    assert counts.get("deferred") == 1
    assert sum(v for k, v in counts.items() if k != "deferred") == 49
    assert head.id not in db.decided and len(db.decided) == 49
    # Rotated with its attempt counted: no longer the oldest, its next retry further on the capped backoff.
    assert head.decision["lookup_attempts"] == 2 and "lookup_retry" not in head.decision
    assert head.decision["lookup_cut_at"] == NOW.isoformat()
    assert head.updated_at == NOW and head.gate_attempted_at == NOW
    assert head.decision["incomplete"] is True  # still selected by the retry, never decided by the cut

    # The next run: the head row no longer heads the selection, the other rows are decided again.
    db.decided.clear()
    again = store.recheck_lookup_failed(db, now=NOW, batch=50, deadline=time.monotonic() + 10.0)  # type: ignore[arg-type]
    counts = await asyncio.wait_for(again, timeout=8)
    assert sum(v for k, v in counts.items() if k != "deferred") == 49
    assert head.decision["lookup_attempts"] == 3


async def test_an_always_slow_row_is_never_given_up(no_io: None, monkeypatch: pytest.MonkeyPatch) -> None:
    """#6237: an always slow row is spaced by the capped backoff, never retired from the retry."""
    rows = [_row(n) for n in range(3)]
    head = rows[0]
    head.decision = {**head.decision, "lookup_attempts": 143}
    db = _Db(rows)
    monkeypatch.setattr(store, "evaluate", _deciding(db, head.id, [0]))

    run = store.recheck_lookup_failed(db, now=NOW, batch=3, deadline=time.monotonic() + 10.0)  # type: ignore[arg-type]
    await asyncio.wait_for(run, timeout=8)
    assert head.decision["lookup_attempts"] == 144
    assert "lookup_retry" not in head.decision and head.decision["incomplete"] is True


async def test_a_row_the_pass_deadline_cuts_is_not_charged_an_attempt(
    no_io: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The row's own limit is longer than the time left: the decision bound cuts it, not its own limit.
    monkeypatch.setattr(store, "LOOKUP_RETRY_ROW_SECONDS", 30.0)
    monkeypatch.setattr(store, "DECIDE_FLOOR_SECONDS", 0.1)
    monkeypatch.setattr(store, "DECIDE_RESERVE_SECONDS", 0.1)
    rows = [_row(n) for n in range(3)]
    head = rows[0]
    before = dict(head.decision)
    stamp = head.updated_at
    db = _Db(rows)
    monkeypatch.setattr(store, "evaluate", _deciding(db, head.id, [0]))

    run = store.recheck_lookup_failed(db, now=NOW, batch=3, deadline=time.monotonic() + 0.3)  # type: ignore[arg-type]
    counts = await asyncio.wait_for(run, timeout=8)
    assert counts.get("deferred") == 3 and db.decided == []
    # Neither charged nor rotated: it keeps its attempts and its place for the next pass.
    assert head.decision == before and head.updated_at == stamp


def test_a_cut_on_a_decision_without_attempts_counts_the_first_one() -> None:
    row = SimpleNamespace(decision={"reason_code": "version_not_verified"}, updated_at=None, gate_attempted_at=None)
    store.mark_lookup_cut(row, row.decision, NOW)
    assert row.decision["lookup_attempts"] == 2 and row.decision["reason_code"] == "version_not_verified"
    assert row.updated_at == NOW


async def test_a_row_limit_never_goes_past_the_pass_deadline() -> None:
    assert store._row_limit(None, time.monotonic() + 10) is None
    assert store._row_limit(4.0, None) == 4.0
    assert store._row_limit(4.0, time.monotonic() + 1.0) <= 1.0  # type: ignore[operator]
    assert store._row_limit(4.0, time.monotonic() - 1.0) == 0.0


async def test_a_bulk_read_that_answers_nothing_says_why_in_the_phases(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _no_access(*_a: Any, **_kw: Any) -> tuple[dict[str, Any], str]:
        return {}, ctem_cve_software.LOOKUP_NO_ACCESS

    async def _fallback(_db: Any) -> str:
        return "reader"

    facts = gate.SignalFacts(
        trigger_path="new_vulnerability",
        lens="world",
        subject_kind="vulnerability",
        subject_ref="CVE-2026-0001",
        source_provider="opencti",
        evidence={"cve": "CVE-2026-0001"},
    )
    monkeypatch.setattr(ctem_cve_software, "cves_bulk", _no_access)
    monkeypatch.setattr(store, "facts_of", lambda _row: facts)
    monkeypatch.setattr(store, "scenario_reader", lambda _row, _fallback: "reader")
    monkeypatch.setattr(store, "default_scenario_reader", _fallback)
    rows = [SimpleNamespace(id="row-1", organization_id="org", state="to_validate")]
    stats: dict[str, float] = {}
    seeded = await store._prefetch_cves_bulk(
        _Db([]),  # type: ignore[arg-type]
        rows,  # type: ignore[arg-type]
        profiles=None,
        release=False,
        deadline=time.monotonic() + 10,
        states=("to_validate",),
        stats=stats,
    )
    assert seeded == 0
    assert stats["bulk_cves_requested"] == 1 and stats["bulk_unanswered_no_access"] == 1
