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

from app.integrations.providers.opencti import cve_reads
from app.services.ctem.assets import cve_software as ctem_cve_software
from app.services.ctem.assets import threat_software as ctem_threat_software
from app.services.ctem.scheduling import background_passes as passes
from app.services.ctem.scheduling import pass_budget
from app.services.ctem.scoping import scope_gate as gate
from app.services.ctem.scoping import scope_gate_store as store

NOW = datetime(2026, 12, 8, 13, 0, tzinfo=UTC)
#: The real OpenCRQ read, kept before the ``no_io`` fixture stubs it.
_REAL_READ_SCENARIOS = store.read_scenarios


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

    async def _scenarios(_db: Any, *, user_id: Any, **_kw: Any) -> gate.ScenarioIndex:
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
    from app.services.ctem.core import product_credentials

    async def _creds(*_a: Any, **_kw: Any) -> Any:
        raise AssertionError("no credential is read past the deadline")

    monkeypatch.setattr(product_credentials, "user_creds", _creds)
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
    from app.services.ctem.core import product_credentials

    async def _creds(*_a: Any, **_kw: Any) -> Any:
        return "http://opencti.invalid", {}

    hangs: list[str] = []
    _hang = _marked_hang(hangs)

    async def _remote(db: Any, _row: Any, *_a: Any, **_kw: Any) -> None:
        await ctem_cve_software.cve_software(db, uuid.uuid4(), ["CVE-2023-38646"])

    monkeypatch.setattr(product_credentials, "user_creds", _creds)
    monkeypatch.setattr(cve_reads, "read_cve_software", _hang)
    monkeypatch.setattr(store, "_with_remote_software", _remote)
    monkeypatch.setattr(store, "DECIDE_RESERVE_SECONDS", 0.2)
    rows = [_row(n) for n in range(50)]
    db = _Db(rows)
    monkeypatch.setattr(store, "evaluate", _deciding(db, [0]))

    deadline = time.monotonic() + 0.6
    counts = await asyncio.wait_for(
        store.recheck_lookup_failed(db, now=NOW, batch=50, deadline=deadline),  # type: ignore[arg-type]
        timeout=_HANG_GUARD_SECONDS,
    )
    # The deadline cut every hanging read it started (#4543: no wall-clock bound, a loaded worker stretches it).
    assert "completed" not in hangs and hangs.count("cancelled") == hangs.count("entered")
    assert counts.get("deferred", 0) > 0


# ── #4293 reopen: the OpenCRQ read, the pass's own stop ────────────────────


async def test_the_risk_scenarios_are_read_once_per_session_across_chunks(
    no_io: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[Any] = []

    async def _scenarios(_db: Any, *, user_id: Any, **kw: Any) -> gate.ScenarioIndex:
        calls.append(kw.get("timeout"))
        return gate.ScenarioIndex()

    clock = SimpleNamespace(now=0.0)
    monkeypatch.setattr(time, "monotonic", lambda: clock.now)
    monkeypatch.setattr(store, "read_scenarios", _scenarios)
    _slow_reads(monkeypatch, clock, 0.01)
    rows = [_row(n) for n in range(store.LOOKUP_RETRY_CHUNK * 2 + 1)]
    db = _Db(rows)
    monkeypatch.setattr(store, "evaluate", _deciding(db, [0]))

    counts = await store.recheck_lookup_failed(db, now=NOW, batch=len(rows), deadline=20.0)  # type: ignore[arg-type]
    assert sum(counts.values()) == len(rows)
    # Three chunks, one OpenCRQ read, bounded by the time left in the pass.
    assert len(calls) == 1 and calls[0] is not None and 0 < calls[0] <= 20.0


async def test_a_hanging_opencrq_read_defers_the_rows_by_the_deadline(
    no_io: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.services.inventory import opencrq_primary_assets as organization_context_opencrq

    async def _connection(*_a: Any, **_kw: Any) -> Any:
        return "http://opencrq.invalid", {}

    hangs: list[str] = []
    _hang = _marked_hang(hangs)

    async def _no_remote(*_a: Any, **_kw: Any) -> None:
        return None

    # The real OpenCRQ read (no_io's stub undone), each call hanging.
    monkeypatch.setattr(store, "read_scenarios", _REAL_READ_SCENARIOS)
    monkeypatch.setattr(organization_context_opencrq, "_opencrq_connection", _connection)
    monkeypatch.setattr(store, "_scenario_index", _hang)
    monkeypatch.setattr(store, "scenario_reader", lambda _row, _fallback: uuid.UUID(int=7))
    monkeypatch.setattr(store, "_with_remote_software", _no_remote)
    monkeypatch.setattr(store, "DECIDE_RESERVE_SECONDS", 0.1)
    # #4409: the OpenCRQ read ends by the decision bound (the pass deadline, or the decide floor past
    # the prefetch when that is later): a floor under the deadline keeps the bound on the deadline here.
    monkeypatch.setattr(store, "DECIDE_FLOOR_SECONDS", 0.1)
    rows = [_row(n) for n in range(10)]
    db = _Db(rows)
    monkeypatch.setattr(store, "evaluate", _deciding(db, [0]))

    counts = await asyncio.wait_for(
        store.recheck_lookup_failed(db, now=NOW, batch=10, deadline=time.monotonic() + 0.3),  # type: ignore[arg-type]
        timeout=_HANG_GUARD_SECONDS,
    )
    # The deadline cut the OpenCRQ read, or came before it started (#4543: no wall-clock bound; 3.00 s in
    # merge_group run 48423631711).
    assert "completed" not in hangs
    assert hangs.count("cancelled") == hangs.count("entered")
    # Never decided without the risk scenarios: every row waits for the next pass.
    assert counts == {"deferred": len(rows)} and db.decided == []


class _Session:
    def __init__(self) -> None:
        self.rolled_back = False

    async def __aenter__(self) -> _Session:
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False

    async def commit(self) -> None:
        return None

    async def rollback(self) -> None:
        self.rolled_back = True


async def test_the_pass_stops_itself_within_the_grace_and_keeps_a_partial_outcome(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import app.core.database as database
    from app.services.ctem.core import pass_records
    from app.services.ctem.scheduling import pass_runs as ctem_pass_runs
    from app.services.ctem.scoping import gate_reads

    kept: list[Any] = []
    cancelled: list[str] = []

    async def _not_paused() -> bool:
        return False

    async def _reads_ready(_deadline: float) -> bool:
        return True

    async def _stuck(_db: Any, *, deadline: float, progress: Any, **_kw: Any) -> dict[str, int]:
        # Two chunks committed, then a read that never answers.
        progress.selected = 50
        progress.committed = {"to_validate": 20, "discarded": 5}
        await asyncio.sleep(60)
        raise AssertionError("unreachable")

    async def _track(_name: str, _settings: Any, work: Any) -> Any:
        result = await work
        kept.append((ctem_pass_runs.state_of(result), result))
        return result

    async def _record_cancel(name: str) -> None:
        cancelled.append(name)

    monkeypatch.setattr(passes, "_paused", _not_paused)
    monkeypatch.setattr(gate_reads, "gate_reads_ready", _reads_ready)
    monkeypatch.setattr(database, "async_session", _Session)
    monkeypatch.setattr(store, "recheck_lookup_failed", _stuck)
    monkeypatch.setattr(ctem_pass_runs, "track", _track)
    monkeypatch.setattr(passes, "_record_cancel", _record_cancel)
    monkeypatch.setattr(pass_budget, "PASS_BUDGET_SECONDS", 0.1)
    monkeypatch.setattr(pass_budget, "PASS_GRACE_SECONDS", 0.3)
    monkeypatch.setattr(passes, "LOOKUP_RETRY_STOP_SECONDS", 0.1)

    await passes.run_pass("lookup retry", passes._lookup_retry)
    # Stopped by its own stop, never cut at the hard limit: the timers fire in order, so a loaded worker
    # that stalls the loop delays both alike and no wall-clock bound is asserted (#4543).
    assert cancelled == []
    ((state, outcome),) = kept
    assert state == pass_records.PARTIAL
    # #4349: the outcome carries the seconds of each step it reached.
    # #6010: and the session set-up, so no part of the run is left outside the phases.
    assert set(outcome.pop("phases")) == {"gate_reads", "session"}
    assert outcome == {"to_validate": 20, "discarded": 5, "deferred": 25, "stopped": 1}


def _marked_hang(hangs: list[str]) -> Any:
    """A remote read that never answers, marking ``entered`` then ``cancelled`` (cut) or ``completed`` (60 s)."""

    async def _hang(*_a: Any, **_kw: Any) -> Any:
        hangs.append("entered")
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            hangs.append("cancelled")
            raise
        hangs.append("completed")

    return _hang


def _hanging_session(hangs: list[str]) -> type:
    """A session whose every read hangs: what a pass meets when its remote reads never answer.

    Each read writes ``entered``, then ``cancelled`` when the pass's limit cuts it, or ``completed`` when it
    ran its whole 60 s: the test asserts on these marks, never on a wall clock a loaded worker stretches.
    """

    class _HangingSession:
        async def __aenter__(self) -> _HangingSession:
            return self

        async def __aexit__(self, *exc: object) -> bool:
            return False

        async def _hang(self, *_a: Any, **_kw: Any) -> Any:
            hangs.append("entered")
            try:
                await asyncio.sleep(60)
            except asyncio.CancelledError:
                hangs.append("cancelled")
                raise
            hangs.append("completed")

        execute = scalar = scalars = get = commit = rollback = flush = _hang

    return _HangingSession


#: A guard against a pass that is not bounded (each read hangs 60 s), never the asserted bound.
_HANG_GUARD_SECONDS = 30.0


@pytest.mark.parametrize(("name", "call"), passes.PASSES, ids=[name for name, _ in passes.PASSES])
async def test_no_pass_of_passes_runs_past_budget_and_grace_when_every_read_hangs(
    name: str, call: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    import app.core.database as database
    from app.core import redis as redis_module

    hangs: list[str] = []

    async def _record_cancel(_name: str) -> None:
        return None

    async def _not_paused() -> bool:
        return False

    async def _no_redis() -> Any:
        raise ConnectionError("no Redis in this test")

    monkeypatch.setattr(database, "async_session", _hanging_session(hangs))
    monkeypatch.setattr(redis_module, "redis_client", _no_redis)
    monkeypatch.setattr(passes, "_paused", _not_paused)
    monkeypatch.setattr(passes, "_record_cancel", _record_cancel)
    monkeypatch.setattr(pass_budget, "PASS_BUDGET_SECONDS", 0.05)
    monkeypatch.setattr(pass_budget, "PASS_GRACE_SECONDS", 0.1)
    monkeypatch.setattr(passes, "LOOKUP_RETRY_STOP_SECONDS", 0.05)
    # The pass itself, as the loop runs it: whatever it reads hangs, it returns. Its duration is not
    # asserted: a loaded xdist worker stalls the event loop for seconds (6.66 s on a 0.15 s limit in
    # merge_group run 48417547877), which delays every timer alike, so a wall-clock bound was flaky.
    await asyncio.wait_for(passes.run_pass(name, call), timeout=_HANG_GUARD_SECONDS)
    # It returned because its own limit cut every read it started, never because a read ran its 60 s.
    assert "completed" not in hangs
    assert hangs.count("cancelled") == hangs.count("entered")
