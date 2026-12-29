# SPDX-License-Identifier: Apache-2.0

"""#6207: on a backlog the new-signal recheck decided about 50 rows a pass, and rotated rows waited past 6 h.

Two causes: after the bulk CVE read, each row whose CVE the bulk read left unanswered read its CVE software and
scores itself, one row after the other (13-20 s of each 25-row batch); and a row the reads stopped at was stamped
with the recheck clock and sent behind the whole backlog, with no attempt count and no age bound. Now the reads the
cache misses are taken for the whole batch at once, on one client and bounded concurrency
(``_prefetch_row_cves``); a rotated row counts its attempts, and on a backlog each batch keeps
``RECHECK_NEW_AGED_ROWS`` places for the oldest rows by record time (``RECHECK_NEW_MAX_AGE`` past the grace).

#6237: the age bound no longer decides a row on what the session holds: every row takes its reads, and a row whose
read never answers stays ``new``, waiting for OpenCTI, retried on the capped backoff (never decided without it).
"""

from __future__ import annotations

import asyncio
import time
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from app.integrations.providers.opencti import cve_reads
from app.services.ctem.assets import cve_software as ctem_cve_software
from app.services.ctem.scoping import scope_gate as gate
from app.services.ctem.scoping import scope_gate_store as store

T0 = datetime(2026, 12, 18, 9, 0, tzinfo=UTC)
GRACE = store.UNDECIDED_GRACE
PASS_EVERY = timedelta(minutes=3)  # production passes started about every 3 min on a backlog (issue #6207)


def _cve(n: int) -> str:
    return f"CVE-2026-{n + 10000:05d}"


def _row(n: int, *, created: datetime, bad: bool = False) -> Any:
    return SimpleNamespace(
        id=uuid.UUID(int=n + 1),
        n=n,
        bad=bad,
        organization_id="org",
        state="new",
        decision=None,
        created_at=created,
        updated_at=created,
        gate_attempted_at=created,
        recorded_by=None,
        decided_at=None,
    )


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
    """A session over ``new`` rows: the aged read (by record time) and the batch read (by the recheck clock)."""

    def __init__(self, rows: list[Any]) -> None:
        self.rows = rows
        self.info: dict[str, Any] = {}
        self.at = T0
        self.aged_answered: list[Any] = []
        self.aged_reads = 0

    def _due(self) -> list[Any]:
        return [r for r in self.rows if r.state == "new" and (r.gate_attempted_at or r.updated_at) < self.at - GRACE]

    async def execute(self, statement: Any) -> Any:
        text = str(statement)
        if "count(" in text:
            raise RuntimeError("no count in this double: the test sets the backlog")
        limit = statement._limit_clause.value
        if "created_at <" in text:
            self.aged_reads += 1
            bound = self.at - GRACE - store.RECHECK_NEW_MAX_AGE
            picked = sorted((r for r in self._due() if r.created_at < bound), key=lambda r: r.created_at)[:limit]
            self.aged_answered = picked
        else:
            held = {id(r) for r in self.aged_answered}
            due = [r for r in self._due() if id(r) not in held]
            picked = sorted(due, key=lambda r: r.gate_attempted_at or r.updated_at)[:limit]
            self.aged_answered = []
        return SimpleNamespace(scalars=lambda: iter(picked))

    def begin_nested(self) -> _Nested:
        return _Nested()

    def in_nested_transaction(self) -> bool:
        return False

    async def commit(self) -> None:
        return None


@pytest.fixture
def sim(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """A fake monotonic clock; a bulk CVE read that answers every CVE but the never-answered ones."""
    state = SimpleNamespace(t=0.0, db=None, row_reads=0, slow_reads=0, aged_reads_seen=[])

    async def _none(*_a: Any, **_kw: Any) -> None:
        return None

    async def _scenarios(_db: Any, *, user_id: Any, timeout: float | None = None) -> gate.ScenarioIndex:
        return gate.ScenarioIndex()

    def _answered(db: Any, row: Any) -> bool:
        hit = store._session_hit(db, ("cve_software", "reader", (_cve(row.n),)))
        return hit is not None and hit[1] == gate.LOOKUP_READ

    async def _evaluate(db: Any, row: Any, **_kw: Any) -> None:
        # The gate's own rule (#2542): a read the subject needed that did not answer leaves the decision incomplete;
        # #6237: the store then keeps the row new, waiting for OpenCTI (``waiting_for_opencti``), never decided.
        if not _answered(db, row):
            record = {"incomplete": True, "reconcile": {"cve_lookup": "OpenCTI did not answer"}}
            store._count_lookup_attempts(record, row.decision)
            row.decision = store.waiting_for_opencti(record, row.decision, db.at)
            store.mark_gate_attempt(row, db.at)
            return
        row.state = "discarded"
        row.decision = {"reason_code": "subject_unresolved", "incomplete": False}
        row.decided_at = db.at
        store.mark_gate_attempt(row, db.at)

    async def _remote(db: Any, row: Any, facts: Any, *_a: Any, **_kw: Any) -> Any:
        # A row's own read: a cache hit (or a failure kept for its key, reused) costs nothing; a read that goes to an
        # OpenCTI that never answers runs to its timeout.
        state.row_reads += 1
        failed = store._session_hit(db, ("failed", "cve_software", "reader", (_cve(row.n),)))
        if row.bad and failed is None:
            state.slow_reads += 1
            state.t += 15.0
        else:
            state.t += 0.05
        return facts

    async def _bulk(_db: Any, _reader: Any, cves: list[str], *, stats: dict[str, float], **_kw: Any) -> Any:
        state.t += 3.0
        bad = {_cve(r.n) for r in state.db.rows if r.bad}
        return {c: (["openssl"], []) for c in cves if c not in bad}, gate.LOOKUP_READ

    async def _reads(_db: Any, _reader: Any, reads: dict[Any, Any], **_kw: Any) -> dict[Any, Any]:
        # One credential lookup and concurrent reads: the never-answered CVEs fail, the others answer.
        state.t += 1.0
        bad = {_cve(r.n) for r in state.db.rows if r.bad}
        return {key: (None if any(c in bad for c in key[2]) else ["openssl"]) for key in reads}

    monkeypatch.setattr(time, "monotonic", lambda: state.t)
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
    monkeypatch.setattr(ctem_cve_software, "cves_bulk", _bulk)
    monkeypatch.setattr(ctem_cve_software, "reads_with_access", _reads)
    monkeypatch.setattr(store, "_previous_new_pass", None)
    monkeypatch.setattr(store, "_new_backlog", store.RECHECK_NEW_BACKLOG_ROWS + 1)
    return state


async def _drain(sim: SimpleNamespace, db: _Backlog) -> dict[str, int]:
    start = sim.t
    progress = store.LookupRetryProgress()
    return await store.drain_new(
        db,  # type: ignore[arg-type]
        now=db.at,
        batch=store.RECHECK_NEW_BATCH,
        budget_seconds=store.RECHECK_NEW_BACKLOG_BUDGET_SECONDS,
        clock=lambda: sim.t,
        deadline=start + store.RECHECK_NEW_BACKLOG_BUDGET_SECONDS,
        progress=progress,
    )


async def test_a_backlog_with_never_answered_cves_decides_the_rest_and_keeps_them_new(sim: SimpleNamespace) -> None:
    created = T0 - GRACE - timedelta(minutes=1)
    rows = [_row(n, created=created, bad=n % 10 == 3) for n in range(1200)]
    db = _Backlog(rows)
    sim.db = db
    good = [r for r in rows if not r.bad]
    passes = 0
    while any(r.state == "new" for r in good) and passes < 200:
        await _drain(sim, db)
        passes += 1
        db.at += PASS_EVERY
    assert all(r.state != "new" for r in good)
    assert all(r.decision["incomplete"] is False for r in good)
    bad = [r for r in rows if r.bad]
    assert len(bad) == 120
    # #6237: the never-answered rows stay New, waiting for OpenCTI: never decided on what the session holds.
    assert all(r.state == "new" for r in bad)
    assert all(r.decision["waiting_for"] == store.WAITING_FOR_OPENCTI for r in bad)
    assert all("reason_code" not in r.decision and "recheck_aged" not in r.decision for r in bad)
    # The never-answered reads were taken once per batch together, never one slow row read after the other.
    assert sim.slow_reads == 0


async def test_a_rotated_row_counts_its_attempts_and_is_never_decided_without_its_read(
    sim: SimpleNamespace,
) -> None:
    created = T0 - GRACE - timedelta(minutes=1)
    rows = [_row(n, created=created) for n in range(3)]
    db = _Backlog(rows)
    sim.db = db
    stop = rows[0]
    # A row rotated undecided: the attempt is counted on its pending decision and the clock moves.
    store.rotate_new(stop, T0)
    assert stop.decision == {"recheck_attempts": 1, "recheck_rotated_at": T0.isoformat()}
    assert stop.gate_attempted_at == T0 and stop.state == "new"
    for _ in range(9):
        store.rotate_new(stop, T0)
    stop.gate_attempted_at = stop.updated_at = created
    reads_before = sim.row_reads
    counts = await store.recheck_new(db, now=T0, batch=3, deadline=sim.t + 60.0)  # type: ignore[arg-type]
    assert sum(n for k, n in counts.items() if k != "deferred") == 3
    # #6237: ten rotations later the row still takes its own read, like the two others: no decision without it.
    assert sim.row_reads - reads_before == 3
    assert stop.decision["recheck_attempts"] == 11
    assert all("recheck_aged" not in r.decision for r in rows)


async def test_the_oldest_rows_take_the_first_places_of_a_backlog_batch(sim: SimpleNamespace) -> None:
    young = [_row(n, created=T0 - GRACE - timedelta(minutes=5)) for n in range(30)]
    old = _row(99, created=T0 - GRACE - store.RECHECK_NEW_MAX_AGE - timedelta(minutes=1))
    # Rotated a moment ago: by the recheck clock alone it would wait behind the whole backlog.
    old.gate_attempted_at = T0 - GRACE - timedelta(seconds=1)
    db = _Backlog([*young, old])
    sim.db = db
    await store.recheck_new(db, now=T0, batch=5, deadline=sim.t + 60.0)  # type: ignore[arg-type]
    assert db.aged_reads == 1
    assert old.state != "new" and "recheck_aged" not in old.decision
    # Off a backlog the batch is selected on the recheck clock alone, as before.
    sim.db = db2 = _Backlog([_row(n, created=T0 - GRACE - timedelta(minutes=5)) for n in range(5)])
    store._new_backlog = 0
    await store.recheck_new(db2, now=T0, batch=5, deadline=sim.t + 60.0)  # type: ignore[arg-type]
    assert db2.aged_reads == 0


async def test_a_25_row_batch_reads_its_missing_cves_together_under_5_seconds(monkeypatch: pytest.MonkeyPatch) -> None:
    """The per-row reads at their measured cost (0.5 s each): one after the other they took 12.5 s."""
    from app.integrations.providers.opencti import capabilities
    from app.services.ctem.core import product_credentials

    in_flight = [0, 0]

    async def _creds(*_a: Any, **_kw: Any) -> tuple[str, dict[str, str]]:
        return "https://opencti.invalid", {}

    async def _software(_client: Any, _base: str, _headers: Any, cves: list[str]) -> list[str]:
        in_flight[0] += 1
        in_flight[1] = max(in_flight[1], in_flight[0])
        try:
            await asyncio.sleep(0.5)
        finally:
            in_flight[0] -= 1
        return ["openssl"]

    monkeypatch.setattr(product_credentials, "user_creds", _creds)
    monkeypatch.setattr(capabilities, "attach_probe", lambda headers, _base: headers)
    monkeypatch.setattr(cve_reads, "read_cve_software", _software)
    monkeypatch.setattr(store, "scenario_reader", lambda _row, _fallback: "reader")
    monkeypatch.setattr(store, "facts_of", lambda row: _facts(row.n))
    monkeypatch.setattr(gate, "matched_cve_ids", lambda facts: [facts.subject_ref])
    rows = [_row(n, created=T0) for n in range(25)]
    db = SimpleNamespace(info={})
    stats: dict[str, float] = {}
    started = time.monotonic()
    seeded = await store._prefetch_row_cves(
        db,  # type: ignore[arg-type]
        rows,
        profiles={},
        release=False,
        deadline=time.monotonic() + 30.0,
        states=("new",),
        stats=stats,
    )
    took = time.monotonic() - started
    assert seeded == 25
    assert took < 5.0
    assert in_flight[1] == ctem_cve_software.BULK_READ_CONCURRENCY
    assert stats["row_cves_read"] == 25 and stats["row_credentials"] >= 0
    for n in range(25):
        assert store._session_hit(db, ("cve_software", "reader", (_cve(n),))) == (("openssl",), gate.LOOKUP_READ)  # type: ignore[arg-type]
    # A second batch over the same session reads nothing again.
    assert await store._prefetch_row_cves(db, rows, profiles={}, release=False, deadline=None, states=("new",)) == 0  # type: ignore[arg-type]
