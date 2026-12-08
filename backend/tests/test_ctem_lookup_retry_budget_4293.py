# SPDX-License-Identifier: Apache-2.0

"""#4293: the lookup retry pass ran past its 20 s budget and 10 s grace under a slow OpenCTI.

Each OpenCTI read of a row took its whole 15 s timeout whatever the time left, so the pass was
cancelled at the hard limit and its transaction rolled back: every row decided in the run was
lost and the same oldest rows were picked again. Each read is now bounded by the time left
before the pass's read deadline, a read past it is not taken, and the rows are committed chunk
by chunk, so a slow OpenCTI costs deferred rows, never the decisions already taken.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from app.services import ctem_cve_software, ctem_threat_software
from app.services import ctem_scope_gate as gate
from app.services import ctem_scope_gate_store as store

NOW = datetime(2026, 12, 8, 13, 0, tzinfo=UTC)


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
        decision={"incomplete": True, "lookup_attempts": 1},
        updated_at=NOW - timedelta(hours=1, seconds=-n),
        recorded_by=None,
    )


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
        self.committed: list[str] = []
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
        self.committed = list(self.decided)


@pytest.fixture
def no_io(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _none(*_a: Any, **_kw: Any) -> None:
        return None

    async def _scenarios(_db: Any, *, user_id: Any) -> gate.ScenarioIndex:
        return gate.ScenarioIndex()

    monkeypatch.setattr(store, "_profile", _none)
    monkeypatch.setattr(store, "_primary_assets", _none)
    monkeypatch.setattr(store, "default_scenario_reader", _none)
    monkeypatch.setattr(store, "read_scenarios", _scenarios)
    monkeypatch.setattr(store, "scenario_reader", lambda _row, _fallback: None)
    monkeypatch.setattr(store, "facts_of", lambda _row: _facts())


def _deciding(db: _Db, stamp: list[int]) -> Any:
    async def _evaluate(_db: Any, row: Any, **_kw: Any) -> None:
        # A retried decision whose read failed again: one more attempt, its updated_at moved.
        stamp[0] += 1
        row.decision = {**row.decision, "lookup_attempts": row.decision["lookup_attempts"] + 1}
        row.updated_at = NOW + timedelta(seconds=stamp[0])
        db.decided.append(row.id)

    return _evaluate


# ── the read deadline ──────────────────────────────────────────────────────


def test_a_read_is_bounded_by_the_time_left(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(time, "monotonic", lambda: 100.0)
    assert ctem_cve_software.read_timeout() == ctem_cve_software.LOOKUP_TIMEOUT_SECONDS
    with ctem_cve_software.read_deadline(103.0):
        assert ctem_cve_software.read_timeout() == 3.0
        assert ctem_threat_software.read_timeout() == 3.0
    with ctem_cve_software.read_deadline(100.0):
        assert ctem_cve_software.read_timeout() is None
        assert ctem_threat_software.read_timeout() is None
    assert ctem_cve_software.read_timeout() == ctem_cve_software.LOOKUP_TIMEOUT_SECONDS


async def test_a_read_past_the_deadline_is_not_taken(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services import ctem_metrics_collector

    async def _creds(*_a: Any, **_kw: Any) -> Any:
        raise AssertionError("no credential is read past the deadline")

    monkeypatch.setattr(ctem_metrics_collector, "_user_creds", _creds)
    reader = uuid.uuid4()
    with ctem_cve_software.read_deadline(time.monotonic() - 1):
        assert await ctem_cve_software.cve_software(None, reader, ["CVE-1"]) == ((), ctem_cve_software.LOOKUP_FAILED)  # type: ignore[arg-type]
        assert await ctem_threat_software.threat_software(None, reader, "t") == ((), ctem_cve_software.LOOKUP_FAILED)  # type: ignore[arg-type]
        _found, how = await ctem_cve_software.cve_scores(None, reader, ["CVE-1"])  # type: ignore[arg-type]
        assert how == ctem_cve_software.LOOKUP_FAILED


# ── the pass: a slow OpenCTI ───────────────────────────────────────────────


def _slow_reads(monkeypatch: pytest.MonkeyPatch, clock: SimpleNamespace, seconds: float) -> None:
    """Every read answers after *seconds*, cut by the read deadline as the real reads are."""

    async def _remote(_db: Any, _row: Any, *_a: Any, **_kw: Any) -> None:
        timeout = ctem_cve_software.read_timeout()
        if timeout is not None:
            clock.now += min(seconds, timeout)

    monkeypatch.setattr(store, "_with_remote_software", _remote)


async def test_a_slow_opencti_ends_the_pass_in_budget_with_its_decisions_kept(
    no_io: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = SimpleNamespace(now=0.0)
    monkeypatch.setattr(time, "monotonic", lambda: clock.now)
    _slow_reads(monkeypatch, clock, 12.0)
    rows = [_row(n) for n in range(50)]
    db = _Db(rows)
    monkeypatch.setattr(store, "evaluate", _deciding(db, [0]))

    deadline = 20.0
    counts = await store.recheck_lookup_failed(db, now=NOW, batch=50, deadline=deadline)  # type: ignore[arg-type]
    await db.commit()  # the caller's commit
    assert clock.now <= deadline  # never past its budget: no cancellation at the hard limit
    assert counts.get("deferred", 0) > 0
    decided = sum(v for k, v in counts.items() if k != "deferred")
    assert decided > 0 and decided + counts["deferred"] == len(rows)
    assert db.committed == db.decided
    for row in rows:
        if row.id in db.decided:
            assert row.decision["lookup_attempts"] == 2


async def test_two_runs_under_the_same_slow_opencti_decide_different_rows(
    no_io: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = SimpleNamespace(now=0.0)
    monkeypatch.setattr(time, "monotonic", lambda: clock.now)
    _slow_reads(monkeypatch, clock, 12.0)
    rows = [_row(n) for n in range(50)]
    db = _Db(rows)
    monkeypatch.setattr(store, "evaluate", _deciding(db, [0]))

    await store.recheck_lookup_failed(db, now=NOW, batch=50, deadline=clock.now + 20.0)  # type: ignore[arg-type]
    first = list(db.decided)
    db.decided.clear()
    await store.recheck_lookup_failed(db, now=NOW, batch=50, deadline=clock.now + 20.0)  # type: ignore[arg-type]
    assert first and db.decided and not set(first) & set(db.decided)


async def test_a_fast_opencti_commits_chunk_by_chunk(no_io: None, monkeypatch: pytest.MonkeyPatch) -> None:
    clock = SimpleNamespace(now=0.0)
    monkeypatch.setattr(time, "monotonic", lambda: clock.now)
    _slow_reads(monkeypatch, clock, 0.01)
    rows = [_row(n) for n in range(store.LOOKUP_RETRY_CHUNK * 2 + 1)]
    db = _Db(rows)
    monkeypatch.setattr(store, "evaluate", _deciding(db, [0]))

    counts = await store.recheck_lookup_failed(db, now=NOW, batch=len(rows), deadline=20.0)  # type: ignore[arg-type]
    assert "deferred" not in counts and sum(counts.values()) == len(rows)
    assert db.commits == 2  # after each full chunk; the caller commits the last one


async def test_hanging_reads_never_carry_the_pass_past_its_deadline(
    no_io: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.services import ctem_metrics_collector

    async def _creds(*_a: Any, **_kw: Any) -> Any:
        return "http://opencti.invalid", {}

    async def _hang(*_a: Any, **_kw: Any) -> Any:
        await asyncio.sleep(60)

    async def _remote(db: Any, _row: Any, *_a: Any, **_kw: Any) -> None:
        await ctem_cve_software.cve_software(db, uuid.uuid4(), ["CVE-2023-38646"])

    monkeypatch.setattr(ctem_metrics_collector, "_user_creds", _creds)
    monkeypatch.setattr(ctem_cve_software, "read_cve_software", _hang)
    monkeypatch.setattr(store, "_with_remote_software", _remote)
    monkeypatch.setattr(store, "DECIDE_RESERVE_SECONDS", 0.2)
    rows = [_row(n) for n in range(50)]
    db = _Db(rows)
    monkeypatch.setattr(store, "evaluate", _deciding(db, [0]))

    started = time.monotonic()
    deadline = started + 0.6
    counts = await asyncio.wait_for(
        store.recheck_lookup_failed(db, now=NOW, batch=50, deadline=deadline),  # type: ignore[arg-type]
        timeout=5.0,
    )
    assert time.monotonic() - started < 0.6 + 0.3
    assert counts.get("deferred", 0) > 0
