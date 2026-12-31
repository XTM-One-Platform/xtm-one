# SPDX-License-Identifier: Apache-2.0

"""#4063: the case sweep, the cases recompute and the signal inbox complete within their budget.

* a sweep with a deadline commits each step as it ends, stops before the next step past the
  deadline, keeps that step in its cursor, and the next sweep resumes from it;
* a step left running by a cancelled sweep runs last at the next sweep;
* the scheduled recompute stops at its deadline, keeps the identities left, and resumes them;
* the cases recompute pass only starts the detached recompute, never waits on it;
* one slow recorder call in the signal inbox is left for a retry within its timeout.

#7019: a deadline is read on a clock the test moves (:class:`_Clock`), so a pause of the machine changes no result.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from types import SimpleNamespace
from typing import Any

import pytest

from app.services.ctem.cases import (
    case_open,
    case_publish,
    cve_case_repair,
    duplicate_merge,
    evidence_waits,
    first_measurement_merge,
    product_labels,
)
from app.services.ctem.core import deadline
from app.services.ctem.scheduling import case_sweep
from app.services.ctem.scoping import pending_events

#: Ends a test that would wait forever; never a measure of speed.
HANG_SECONDS = 60


class _Clock:
    """Stands for the ``time`` module of one module under test: it moves only when a test advances it.

    Set on that module's own ``time`` name, never on ``time.monotonic``, which the event loop reads.
    """

    def __init__(self) -> None:
        self.now = 1000.0

    def monotonic(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class _Redis:
    def __init__(self) -> None:
        self.kv: dict[str, Any] = {}

    async def get(self, key: str) -> Any:
        return self.kv.get(key)

    async def set(self, key: str, value: Any, nx: bool = False, ex: int | None = None) -> bool:
        if nx and key in self.kv:
            return False
        self.kv[key] = value
        return True

    async def delete(self, key: str) -> None:
        self.kv.pop(key, None)

    async def exists(self, key: str) -> int:
        return int(key in self.kv)


class _Db:
    def __init__(self) -> None:
        self.commits = 0

    async def commit(self) -> None:
        self.commits += 1

    async def execute(self, *_a: Any, **_k: Any) -> Any:
        return SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: []))


@pytest.fixture
def redis(monkeypatch: pytest.MonkeyPatch) -> _Redis:
    from app.core import redis as redis_module

    fake = _Redis()

    async def client() -> _Redis:
        return fake

    monkeypatch.setattr(redis_module, "redis_client", client)
    return fake


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> _Clock:
    """The clock the sweep reads its deadline on."""
    fake = _Clock()
    for module in (case_sweep, deadline):
        monkeypatch.setattr(module, "time", fake)
    return fake


def _steps(
    monkeypatch: pytest.MonkeyPatch,
    ran: list[str],
    clock: _Clock | None = None,
    slow: dict[str, float] | None = None,
) -> None:
    """Every sweep step recorded in *ran*; a step named in *slow* takes that long on *clock*, given with it."""
    from app.services.ctem.cases import case_asset_retire as ctem_case_asset_retire
    from app.services.ctem.cases import case_demo as ctem_case_demo
    from app.services.ctem.cases import case_drift_declared as ctem_case_drift_declared
    from app.services.ctem.cases import case_opening
    from app.services.ctem.cases import case_owner as ctem_case_owner
    from app.services.ctem.cases import case_stall as ctem_case_stall
    from app.services.ctem.cases import case_title_count as ctem_case_title_count

    slow = slow or {}

    def spend(name: str) -> None:
        if name in slow:
            assert clock is not None, "a slow step needs the clock it takes its time on"
            clock.advance(slow[name])

    def step(name: str) -> Any:
        async def run(*_a: Any, **_k: Any) -> int:
            ran.append(name)
            spend(name)
            return 0

        return run

    async def may_open(_db: object, _vertical: str) -> bool:
        return True

    async def opening(*_a: Any, **_k: Any) -> None:
        ran.append("opening")
        spend("opening")

    async def published(_events: Any) -> int:
        return 0

    monkeypatch.setattr(case_opening, "may_open_waiting", may_open)
    monkeypatch.setattr(case_open, "open_waiting", opening)
    monkeypatch.setattr(ctem_case_owner, "backfill_owners", step("owners"))
    monkeypatch.setattr(ctem_case_asset_retire, "close_retired_asset_cases", step("retired"))
    monkeypatch.setattr(ctem_case_drift_declared, "close_declared_drift_cases", step("declared"))
    monkeypatch.setattr(duplicate_merge, "merge_open_duplicates", step("merge"))
    monkeypatch.setattr(first_measurement_merge, "merge_first_measurement_cases", step("merge first"))
    monkeypatch.setattr(product_labels, "backfill_product_labels", step("labels"))
    monkeypatch.setattr(cve_case_repair, "repair_cve_cases", step("repair"))
    monkeypatch.setattr(case_publish, "announce_unannounced", step("announce"))
    monkeypatch.setattr(evidence_waits, "sweep_evidence_waits", step("evidence waits"))
    monkeypatch.setattr(ctem_case_stall, "sweep_stalled", step("stall"))

    # #4385: part of the stall step, recorded under it.
    async def no_demo_cards(*_a: Any, **_k: Any) -> int:
        return 0

    monkeypatch.setattr(ctem_case_demo, "expire_demo_cards", no_demo_cards)
    monkeypatch.setattr(case_sweep, "_sweep_data_context", step("data context"))
    monkeypatch.setattr(case_sweep, "_sweep_deadline_risks", step("deadline risks"))
    monkeypatch.setattr(ctem_case_title_count, "recount_open_titles", step("titles"))
    monkeypatch.setattr("app.services.ctem.cases.drift_titles.retitle_open_drift_cases", no_demo_cards)
    monkeypatch.setattr(case_publish, "publish_pending", published)


async def test_a_sweep_stops_at_its_deadline_commits_each_step_and_resumes_there(
    monkeypatch: pytest.MonkeyPatch, redis: _Redis, clock: _Clock
) -> None:
    ran: list[str] = []
    _steps(monkeypatch, ran, clock, slow={"retired": 20})
    db = _Db()
    counts = await case_sweep.sweep(db, events=pending_events.PendingEvents(), deadline=clock.now + 10)  # type: ignore[arg-type]
    # The slow step ran past the deadline; the sweep stopped before the next one.
    assert ran == ["opening", "owners", "retired"]
    assert db.commits == 3
    stopped = case_sweep.SWEEP_STEPS.index("declared")
    assert counts["stopped_at_step"] == stopped and counts["steps_done"] == 3
    assert redis.kv[case_sweep.SWEEP_STEP_KEY.format(vertical="cyber")] == f"{stopped}:next"

    ran.clear()
    _steps(monkeypatch, ran)
    counts = await case_sweep.sweep(_Db(), events=pending_events.PendingEvents(), deadline=clock.now + 60)  # type: ignore[arg-type]
    assert "stopped_at_step" not in counts
    # Resumed from the step it stopped at. #7486: the steps done before it are not run again.
    assert ran[0] == "declared" and ran[-1] == "titles" and not {"opening", "owners", "retired"} & set(ran)
    assert counts["steps_done"] == len(case_sweep.SWEEP_STEPS) - 3
    assert counts["round_steps_done"] == len(case_sweep.SWEEP_STEPS)
    assert case_sweep.SWEEP_STEP_KEY.format(vertical="cyber") not in redis.kv


async def test_a_step_left_running_by_a_cancelled_sweep_runs_last(
    monkeypatch: pytest.MonkeyPatch, redis: _Redis, clock: _Clock
) -> None:
    stuck = case_sweep.SWEEP_STEPS.index("announce")
    redis.kv[case_sweep.SWEEP_STEP_KEY.format(vertical="cyber")] = f"{stuck}:running"
    ran: list[str] = []
    _steps(monkeypatch, ran)
    await case_sweep.sweep(_Db(), events=pending_events.PendingEvents(), deadline=clock.now + 60)  # type: ignore[arg-type]
    assert ran[0] == "evidence waits" and ran[-1] == "announce"


@pytest.mark.parametrize("last", [True, False])
async def test_an_owners_step_out_of_time_is_gone_on_with_at_the_next_cycle(
    monkeypatch: pytest.MonkeyPatch, redis: _Redis, clock: _Clock, last: bool
) -> None:
    """#6596: a sweep whose last step, the owners, stopped at the deadline is not complete."""
    key, owners = case_sweep.SWEEP_STEP_KEY.format(vertical="cyber"), case_sweep.SWEEP_STEPS.index("owners")
    # Cancelled inside the owners step, the last sweep left it to run last.
    redis.kv[key] = f"{owners}:running" if last else f"{owners}:next"
    ran: list[str] = []
    _steps(monkeypatch, ran, clock, slow={"owners": 20})
    counts = await case_sweep.sweep(_Db(), events=pending_events.PendingEvents(), deadline=clock.now + 10)  # type: ignore[arg-type]
    assert ran[-1] == "owners"
    # Run first, the sweep stops before the step after it, as for any step.
    resumed = "owners" if last else "retired"
    assert counts["stopped_at_step"] == case_sweep.SWEEP_STEPS.index(resumed)
    assert redis.kv[key] == f"{case_sweep.SWEEP_STEPS.index(resumed)}:next"

    ran.clear()
    _steps(monkeypatch, ran)
    counts = await case_sweep.sweep(_Db(), events=pending_events.PendingEvents(), deadline=clock.now + 60)  # type: ignore[arg-type]
    assert ran[0] == resumed and "owners" in ran
    assert "stopped_at_step" not in counts and key not in redis.kv


async def test_a_sweep_without_deadline_runs_every_step_and_leaves_the_commit_to_the_caller(
    monkeypatch: pytest.MonkeyPatch, redis: _Redis, clock: _Clock
) -> None:
    ran: list[str] = []
    _steps(monkeypatch, ran)
    db = _Db()
    counts = await case_sweep.sweep(db, events=pending_events.PendingEvents())  # type: ignore[arg-type]
    assert ran[0] == "opening" and ran[-1] == "titles"
    assert db.commits == 0 and "stopped_at_step" not in counts


async def test_a_sweep_stopped_at_its_deadline_gives_its_slot_back(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.core import database
    from app.services.ctem.cases import case_routing as ctem_case_routing
    from app.services.ctem.scheduling import background_passes as passes
    from app.services.ctem.scoping import parked_recheck

    released: list[bool] = []

    async def due() -> bool:
        return True

    async def release() -> None:
        released.append(True)

    async def no_catch_up(**_kw: Any) -> int:
        return 0

    async def not_paused() -> bool:
        return False

    async def stopped_sweep(*_a: Any, **_k: Any) -> dict[str, int]:
        return {"opened": 1, "stopped_at_step": 3}

    async def must_not_run(*_a: Any, **_k: Any) -> Any:
        raise AssertionError("a stopped sweep runs no cleanup past its deadline")

    class _Session(_Db):
        async def __aenter__(self) -> _Session:
            return self

        async def __aexit__(self, *_exc: Any) -> bool:
            return False

    monkeypatch.setattr(passes, "_paused", not_paused)
    monkeypatch.setattr(case_sweep, "sweep_due", due)
    monkeypatch.setattr(case_sweep, "release_sweep_slot", release)
    monkeypatch.setattr(case_sweep, "sweep", stopped_sweep)
    monkeypatch.setattr(ctem_case_routing, "catch_up", no_catch_up)
    monkeypatch.setattr(parked_recheck, "recheck_parked", must_not_run)
    monkeypatch.setattr(database, "async_session", lambda: _Session())
    from app.services.ctem.cases import cases_store as ctem_cases_store

    monkeypatch.setattr(ctem_cases_store, "cancel_orphaned_close_work", must_not_run)
    # The deadline has passed: no recheck, the sweep stops, no cleanup, the slot is given back.
    await passes._case_sweep(time.monotonic() - 1)
    assert released == [True]


async def test_the_scheduled_recompute_stops_at_its_deadline_and_resumes_the_identities_left(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.services import organizations
    from app.services.ctem.cases import cases_refresh as refresh
    from app.services.ctem.cases import cases_source as source

    fake = _Redis()
    clock = _Clock()

    async def client() -> _Redis:
        return fake

    async def primary(_db: Any) -> Any:
        return SimpleNamespace(id=uuid.uuid4())

    async def identities(_db: Any, _vertical: str) -> list[str]:
        return ["a", "b", "c"]

    async def minutes(_db: Any) -> int:
        return 15

    calls: list[str] = []

    async def recompute_for_user(_db: Any, *, organization_id: Any, user_id: str, vertical: str) -> dict[str, Any]:
        calls.append(user_id)
        clock.advance(20)
        return {"applied": True, "missing": []}

    monkeypatch.setattr(refresh, "time", clock)
    monkeypatch.setattr(refresh, "_redis", client)
    monkeypatch.setattr(organizations, "get_primary", primary)
    monkeypatch.setattr(refresh, "pass_identities", identities)
    monkeypatch.setattr(refresh, "interval_minutes", minutes)
    monkeypatch.setattr(source, "recompute_for_user", recompute_for_user)

    first = await refresh.scheduled_pass(_Db(), deadline=clock.now + 10)  # type: ignore[arg-type]
    assert first == {"identities": 1, "applied": 1, "skipped": 0, "deferred": 2}
    # The next cycle resumes the two identities left, though the interval slot is held.
    second = await refresh.scheduled_pass(_Db(), deadline=clock.now + 60)  # type: ignore[arg-type]
    assert second == {"identities": 2, "applied": 2, "skipped": 0}
    assert calls == ["a", "b", "c"]
    # Then nothing is left and the slot holds for the interval.
    assert await refresh.scheduled_pass(_Db(), deadline=clock.now + 60) is None  # type: ignore[arg-type]


async def test_a_recompute_with_its_deadline_past_does_no_work(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services import organizations
    from app.services.ctem.cases import cases_refresh as refresh

    async def must_not_run(_db: Any) -> Any:
        raise AssertionError("no read past the deadline")

    monkeypatch.setattr(organizations, "get_primary", must_not_run)
    assert await refresh.scheduled_pass(_Db(), deadline=time.monotonic() - 1) is None  # type: ignore[arg-type]


async def test_the_cases_recompute_pass_starts_the_recompute_detached_once(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services.ctem.scheduling import background_passes as passes

    gate = asyncio.Event()
    started: list[float] = []

    async def slow(deadline: float) -> None:
        started.append(deadline)
        await gate.wait()

    clock = _Clock()
    monkeypatch.setattr(passes, "time", clock)
    monkeypatch.setattr(passes, "_run_cases_refresh", slow)
    # The recompute ends only once the gate opens, below: a pass that waited on it would never return.
    async with asyncio.timeout(HANG_SECONDS):
        await passes._cases_refresh(clock.now + 20)
        await passes._cases_refresh(clock.now + 20)
    await asyncio.sleep(0)
    # A second pass while the first recompute runs starts none.
    assert started == [clock.now + passes.REFRESH_BUDGET_SECONDS]
    gate.set()
    for task in list(passes._REFRESH_TASKS):
        await task


@pytest.mark.parametrize("attempts", [0, 4])
async def test_a_slow_recorder_is_left_for_a_retry_within_its_timeout(
    monkeypatch: pytest.MonkeyPatch, attempts: int
) -> None:
    """A timeout leaves the delivery for a retry, past MAX_ATTEMPTS too: a slow recording is not a failed one.

    #4152: the timeout spends an attempt (never given back), so the drain, which reads the fewest
    attempts first, puts a delivery slow every time behind the others; MAX_SLOW_ATTEMPTS dead-letters it (#4280).
    """
    from app.core import database
    from app.services.ctem.cases import inbox_drain
    from app.services.ctem.signals import signal_inbox as inbox

    assert attempts + 1 >= inbox.MAX_ATTEMPTS or attempts == 0
    rows = [
        SimpleNamespace(
            id=i,
            provider="opencti",
            integration_id="i",
            event_key="update",
            payload={},
            verified=True,
            attempts=attempts,
            created_at=i,
        )
        for i in range(2)
    ]

    class _Session:
        async def __aenter__(self) -> _Session:
            return self

        async def __aexit__(self, *_exc: Any) -> bool:
            return False

        async def execute(self, _statement: Any) -> Any:
            return SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: rows))

        async def commit(self) -> None:
            return None

    deleted: list[int] = []

    async def record(*_a: Any, **_k: Any) -> bool:
        await asyncio.Event().wait()  # Never set: only the timeout ends it.
        return True

    timeouts: list[float | None] = []
    wait_for = asyncio.wait_for

    async def noted_wait_for(awaitable: Any, timeout: float | None) -> Any:
        timeouts.append(timeout)
        return await wait_for(awaitable, timeout)

    async def delete(row_id: int) -> None:
        deleted.append(row_id)

    given_back: list[int] = []

    async def give_back(row_ids: list[int]) -> None:
        given_back.extend(row_ids)

    monkeypatch.setattr(database, "async_session", lambda: _Session())
    monkeypatch.setattr(inbox_drain, "record", record)
    # #4280: these deliveries name no listener; the recorded_noop pre-filter is not what this test reads.
    monkeypatch.setattr(inbox, "settles_as_noop", lambda *_a, **_k: False)
    monkeypatch.setattr(inbox, "_delete_many", lambda ids, _one=delete: asyncio.gather(*(_one(i) for i in ids)))
    monkeypatch.setattr(inbox, "_give_back", give_back)
    retried: list[int] = []

    async def retry(row_id: int, _error: str) -> None:
        retried.append(row_id)

    monkeypatch.setattr(inbox, "_retry", retry)
    monkeypatch.setattr(inbox, "RECORD_TIMEOUT_SECONDS", 0.05)
    monkeypatch.setattr(asyncio, "wait_for", noted_wait_for)
    async with asyncio.timeout(HANG_SECONDS):
        counts = await inbox_drain.drain(2)
    assert timeouts == [0.05, 0.05]
    assert counts["retried"] == 2 and counts["recorded"] == 0 and counts["dead_lettered"] == 0
    assert deleted == []
    assert given_back == []
    assert retried == [0, 1]
