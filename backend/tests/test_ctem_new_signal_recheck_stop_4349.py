# SPDX-License-Identifier: Apache-2.0

"""#4349: the new-signal recheck was cancelled at the 30 s hard limit and decided nothing.

The #4293 self-stop reached the lookup retry only: ``_new_signal_recheck`` ran ``drain_new`` until
``run_pass`` cancelled it, rolling back the open batch, while signals stayed ``new``. And the
organization's profile and link index were rebuilt inside the pass's budget, leaving the reads and
decisions no time, so every row was deferred. Now:

- both decide passes stop themselves inside the grace (``partial``, committed batches kept);
- both decide on the gate reads the signal inbox keeps, never rebuilt inside a pass;
- ``_decide_again`` answers the seconds of each step (``phases``) in the pass outcome;
- a decide pass that decides 0 rows on its newest runs while rows wait is a fleet-health finding.

dev-docs/ctem-cases.md section 9bis.3 is the contract.
"""

from __future__ import annotations

import asyncio
import json
import time
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from app.services import fleet_health_signals as signals
from app.services.ctem.core import pass_records, redis_connection
from app.services.ctem.scheduling import background_passes as passes
from app.services.ctem.scheduling import pass_budget
from app.services.ctem.scheduling import pass_runs as ctem_pass_runs
from app.services.ctem.scoping import gate_reads
from app.services.ctem.scoping import scope_gate as gate
from app.services.ctem.scoping import scope_gate_store as store
from app.services.ctem.signals import signal_inbox as ctem_signal_inbox

NOW = datetime(2026, 12, 8, 20, 30, tzinfo=UTC)


def _row(n: int) -> Any:
    return SimpleNamespace(
        id=f"row-{n}",
        organization_id="org",
        state="new",
        decision=None,
        updated_at=NOW - timedelta(hours=1, seconds=-n),
        recorded_by=None,
    )


class _Nested:
    async def __aenter__(self) -> _Nested:
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False


class _Db:
    """A session over ``new`` rows: each select answers the rows still new, commits are counted."""

    def __init__(self, rows: list[Any]) -> None:
        self.rows = rows
        self.info: dict[str, Any] = {}
        self.commits = 0

    async def execute(self, _statement: Any) -> Any:
        left = sorted((r for r in self.rows if r.state == "new"), key=lambda r: r.updated_at)
        return SimpleNamespace(scalars=lambda: iter(left))

    def begin_nested(self) -> _Nested:
        return _Nested()

    async def commit(self) -> None:
        self.commits += 1


class _Session:
    async def __aenter__(self) -> _Session:
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False

    async def commit(self) -> None:
        return None

    async def rollback(self) -> None:
        # #5083: the stop path releases the session (#4687); a fake without it logged a traceback inside
        # the timed window and pushed a loaded runner past the hard cut.
        return None

    async def invalidate(self) -> None:
        return None


def _deciding() -> Any:
    async def _evaluate(_db: Any, row: Any, **_kw: Any) -> None:
        row.state = "to_validate"
        row.updated_at = NOW

    return _evaluate


@pytest.fixture
def no_io(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _none(*_a: Any, **_kw: Any) -> None:
        return None

    async def _scenarios(_db: Any, *, user_id: Any, **_kw: Any) -> gate.ScenarioIndex:
        return gate.ScenarioIndex()

    async def _all_prepared(_db: Any, rows: list[Any], **_kw: Any) -> int:
        return len(rows)

    monkeypatch.setattr(store, "_profile", _none)
    monkeypatch.setattr(store, "_primary_assets", _none)
    monkeypatch.setattr(store, "default_scenario_reader", _none)
    monkeypatch.setattr(store, "read_scenarios", _scenarios)
    monkeypatch.setattr(store, "prepare_cve_reads", _all_prepared)
    monkeypatch.setattr(store, "scenario_reader", lambda _row, _fallback: None)
    monkeypatch.setattr(store, "evaluate", _deciding())


@pytest.fixture
def pass_env(monkeypatch: pytest.MonkeyPatch) -> dict[str, list[Any]]:
    """The pass as the loop runs it, its outcome and cancellations captured, no Redis."""
    import app.core.database as database

    seen: dict[str, list[Any]] = {"kept": [], "cancelled": []}

    async def _due() -> bool:
        return True

    async def _ready(_deadline: float) -> bool:
        return True

    async def _track(_name: str, _settings: Any, work: Any) -> Any:
        result = await work
        seen["kept"].append((ctem_pass_runs.state_of(result), result))
        return result

    async def _record_cancel(name: str) -> None:
        seen["cancelled"].append(name)

    monkeypatch.setattr(store, "recheck_new_due", _due)
    monkeypatch.setattr(gate_reads, "gate_reads_ready", _ready)
    # Never the process-wide kept reads: each test shares a cache of its own.
    fresh: dict[tuple[Any, ...], tuple[float, Any]] = {}
    monkeypatch.setattr(ctem_signal_inbox, "shared_gate_reads", lambda: fresh)
    monkeypatch.setattr(database, "async_session", _Session)
    monkeypatch.setattr(ctem_pass_runs, "track", _track)
    monkeypatch.setattr(passes, "_record_cancel", _record_cancel)
    monkeypatch.setattr(pass_budget, "PASS_BUDGET_SECONDS", 0.1)
    # #5083: the self-stop under test lands at budget + LOOKUP_RETRY_STOP_SECONDS (0.2 s); the grace is only
    # the distance to the hard cut, wide enough that event-loop lag on a loaded CI runner never reaches it.
    monkeypatch.setattr(pass_budget, "PASS_GRACE_SECONDS", 1.0)
    monkeypatch.setattr(passes, "LOOKUP_RETRY_STOP_SECONDS", 0.1)
    return seen


# ── the self-stop ──────────────────────────────────────────────────────────


async def test_the_new_signal_recheck_stops_itself_inside_the_grace_keeping_committed_batches(
    pass_env: dict[str, list[Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _stuck(_db: Any, *, deadline: float, progress: Any, **_kw: Any) -> dict[str, int]:
        # Two batches committed, then a read that never answers.
        progress.selected = 1500
        progress.committed = {"to_validate": 900, "discarded": 100}
        await asyncio.sleep(60)
        raise AssertionError("unreachable")

    monkeypatch.setattr(store, "drain_new", _stuck)
    took = await passes.run_pass("new-signal recheck", passes._new_signal_recheck)
    assert took < pass_budget.PASS_BUDGET_SECONDS + pass_budget.PASS_GRACE_SECONDS
    assert pass_env["cancelled"] == []  # never cut at the hard limit
    ((state, outcome),) = pass_env["kept"]
    assert state == pass_records.PARTIAL
    assert "gate_reads" in outcome.pop("phases")
    assert outcome == {"to_validate": 900, "discarded": 100, "deferred": 500, "stopped": 1}


async def test_a_hanging_profile_read_ends_the_recheck_partial_never_cancelled(
    no_io: None, pass_env: dict[str, list[Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _hang(*_a: Any, **_kw: Any) -> None:
        await asyncio.sleep(60)

    monkeypatch.setattr(store, "_profile", _hang)
    monkeypatch.setattr(store, "_primary_assets", _hang)

    rows = [_row(n) for n in range(10)]

    class _Rows(_Session):
        def __init__(self) -> None:
            self.info: dict[str, Any] = {}

        async def execute(self, _statement: Any) -> Any:
            return SimpleNamespace(scalars=lambda: iter(rows))

        def begin_nested(self) -> _Nested:
            return _Nested()

    import app.core.database as database

    monkeypatch.setattr(database, "async_session", _Rows)
    took = await passes.run_pass("new-signal recheck", passes._new_signal_recheck)
    assert took < pass_budget.PASS_BUDGET_SECONDS + pass_budget.PASS_GRACE_SECONDS
    assert pass_env["cancelled"] == []
    ((state, outcome),) = pass_env["kept"]
    assert state == pass_records.PARTIAL
    assert outcome["stopped"] == 1 and outcome["deferred"] == 10
    assert all(r.state == "new" for r in rows)


async def test_without_kept_gate_reads_the_pass_selects_nothing_and_says_why(
    pass_env: dict[str, list[Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _not_ready(_deadline: float) -> bool:
        return False

    async def _never(*_a: Any, **_kw: Any) -> dict[str, int]:
        raise AssertionError("the drain ran without its reads")

    monkeypatch.setattr(gate_reads, "gate_reads_ready", _not_ready)
    monkeypatch.setattr(store, "drain_new", _never)
    await passes.run_pass("new-signal recheck", passes._new_signal_recheck)
    ((state, outcome),) = pass_env["kept"]
    assert state == pass_records.PARTIAL
    assert outcome["gate_reads_pending"] == 1 and outcome["stopped"] == 1


async def test_the_gate_reads_wait_ends_by_its_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _slow_build(_deadline: float) -> bool:
        await asyncio.sleep(60)
        return True

    monkeypatch.setattr(gate_reads, "cached_reads_ready", _slow_build)
    started = time.monotonic()
    assert await gate_reads.gate_reads_ready(started + 0.05) is False
    assert time.monotonic() - started < 0.5


def test_both_decide_passes_share_the_kept_gate_reads() -> None:
    assert ctem_signal_inbox.shared_gate_reads() is ctem_signal_inbox._SHARED_GATE_READS


# ── the decision keeps its budget ──────────────────────────────────────────


async def test_slow_profile_reads_are_taken_once_and_rows_still_get_decided(
    no_io: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = {"profile": 0, "fallback": 0}

    async def _slow_profile(_db: Any, _org: Any) -> object:
        calls["profile"] += 1
        await asyncio.sleep(0.05)
        return object()

    async def _fallback(_db: Any) -> str:
        calls["fallback"] += 1
        return "reader-1"

    monkeypatch.setattr(store, "_profile", _slow_profile)
    monkeypatch.setattr(store, "default_scenario_reader", _fallback)
    rows = [_row(n) for n in range(6)]
    kept: dict[tuple[Any, ...], tuple[float, Any]] = {}
    progress = store.LookupRetryProgress()
    with store.shared_reads(kept):
        # Three batches in three sessions, as three passes would: the reads are built once.
        for start in range(0, 6, 2):
            counts = await store.recheck_new(
                _Db(rows[start : start + 2]),
                now=NOW,
                batch=2,
                deadline=time.monotonic() + 5.0,
                progress=progress,
            )
            assert counts == {"to_validate": 2}  # decided > 0
    assert calls == {"profile": 1, "fallback": 1}
    assert progress.selected == 6
    assert {"profile", "prefetch", "decide"} <= set(progress.phases)
    assert progress.phases["profile"] >= 0.05


async def test_decide_again_answers_its_phase_durations(no_io: None) -> None:
    phases: dict[str, float] = {}
    counts = await store._decide_again(_Db([]), [_row(1), _row(2)], now=NOW, isolate=True, phases=phases)
    assert counts == {"to_validate": 2}
    # #4409 third reopen: with the rows the decision step got (the slowest row is named once it took time).
    # The slowest row's keys exist only when its decision took a measurable time (rounded to the
    # millisecond), which depends on the runner: they are allowed, never required.
    named = {key for key in phases if key != "slowest_row" and not key.startswith("slowest_row_")}
    # #5988: the decision step also answers how many of its rows it decided.
    # #6359: the batch's related-signals read is a phase of its own (``related_read``).
    assert named == {"profile", "prefetch", "related_read", "scenarios", "decide", "rows_prepared", "rows_decided"}
    assert phases["rows_prepared"] == 2
    assert phases["rows_decided"] == 2
    assert all(seconds >= 0 for seconds in phases.values())


async def test_the_drain_keeps_its_progress_current_batch_by_batch(no_io: None) -> None:
    rows = [_row(n) for n in range(5)]
    progress = store.LookupRetryProgress()
    counts = await store.drain_new(_Db(rows), now=NOW, batch=2, progress=progress)
    # The double answers every row still new, so one batch decides them and the next finds none.
    assert counts == {"to_validate": 5, "batches": 1}
    assert progress.committed == {"to_validate": 5}
    assert progress.selected == 5
    assert progress.outcome() == {"to_validate": 5}


# ── the stalled finding ─────────────────────────────────────────────────────


class _History:
    """A Redis double for the pass history: one sorted set per pass."""

    def __init__(self, runs: dict[str, list[dict[str, Any]]]) -> None:
        self.runs = runs

    async def zrevrangebyscore(self, key: str, _high: Any, _low: Any, start: int = 0, num: int = 0) -> list[str]:
        name = key.split(":")[2]
        return [json.dumps(run) for run in self.runs.get(name, [])][start : start + num]


def _run(outcome: dict[str, Any], state: str = "completed") -> dict[str, Any]:
    return {"started_at": NOW.isoformat(), "state": state, "outcome": outcome}


@pytest.fixture
def history(monkeypatch: pytest.MonkeyPatch) -> dict[str, list[dict[str, Any]]]:
    runs: dict[str, list[dict[str, Any]]] = {}

    async def _redis() -> _History:
        return _History(runs)

    monkeypatch.setattr(redis_connection, "connect", _redis)
    return runs


async def test_a_pass_that_decides_nothing_run_after_run_is_a_finding(history: dict[str, list[dict[str, Any]]]) -> None:
    history["new_signal_recheck"] = [_run({"deferred": 500})] * 4 + [_run({}, state="failed")]
    history["lookup_retry"] = [_run({"to_validate": 3, "deferred": 497})] * 5
    stalled = await ctem_pass_runs.stalled_passes()
    assert list(stalled) == ["new_signal_recheck"]
    assert stalled["new_signal_recheck"]["deferred"] == 500
    [finding] = await signals._stalled_pass_findings()
    assert finding.kind == "ctem_pass_stalled"
    assert finding.evidence == ["new_signal_recheck:500"]
    assert "decided 0 rows on its last 5 runs, 500 left waiting" in finding.summary
    assert signals.FINDING_FIX["ctem_pass_stalled"] == signals.FIX_OWNER


async def test_an_idle_or_short_history_is_no_finding(history: dict[str, list[dict[str, Any]]]) -> None:
    # Nothing past the grace: runs that decide nothing and leave nothing are healthy.
    history["new_signal_recheck"] = [_run({})] * 5
    history["lookup_retry"] = [_run({"deferred": 500})] * 3
    assert await ctem_pass_runs.stalled_passes() == {}
    assert await signals._stalled_pass_findings() == []


def test_decided_rows_counts_states_only() -> None:
    run = _run({"to_validate": 2, "confirmed": 1, "deferred": 9, "stopped": 1, "batches": 1, "phases": {"x": 1.0}})
    assert ctem_pass_runs.decided_rows(run) == 3
