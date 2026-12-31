# SPDX-License-Identifier: Apache-2.0

"""#4084: the case sweep always moves on, whatever the work before it spent.

* #6628: the parked-signal recheck is a pass of its own: the sweep never calls it, so its steps have
  the whole budget;
* the sweep runs at least one step per call, even when the catch-up before it spent the budget, so its
  cursor moves on every call and over :data:`SWEEP_STEPS` calls every step runs;
* ``catch_up`` with a deadline already past returns without any read or ask;
* a sweep stopped before its first step (``stopped_at_step`` 0) is still logged;
* reopened after #4086: a step forced past the deadline gets a short floor of its own
  (:data:`FORCED_STEP_SECONDS`), the ``declared`` step stops at its deadline and never waits on a case
  row another writer holds (``SKIP LOCKED``), and every sweep is logged with ``steps_done``.

dev-docs/ctem-cases.md section 9bis.3 is the contract.
"""

from __future__ import annotations

import logging
import time
from typing import Any

import pytest

from app.services.ctem.scheduling import background_passes as passes
from app.services.ctem.scheduling import case_sweep, pass_budget
from app.services.ctem.scoping import pending_events
from tests.test_ctem_pass_deadlines_4063 import _Db, _Redis, _steps


class _Session(_Db):
    async def __aenter__(self) -> _Session:
        return self

    async def __aexit__(self, *_exc: Any) -> bool:
        return False


@pytest.fixture
def redis(monkeypatch: pytest.MonkeyPatch) -> _Redis:
    from app.core import redis as redis_module

    fake = _Redis()

    async def client() -> _Redis:
        return fake

    monkeypatch.setattr(redis_module, "redis_client", client)
    return fake


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch, redis: _Redis) -> dict[str, Any]:
    """``_case_sweep`` with a catch-up that ignores its deadline and spends the whole pass budget."""
    from app.core import database
    from app.services import coordination_retention
    from app.services.ctem.cases import case_routing as ctem_case_routing
    from app.services.ctem.scoping import parked_recheck

    state: dict[str, Any] = {"ran": [], "rechecks": 0, "released": 0, "catch_up_seconds": 0.06}

    async def not_paused() -> bool:
        return False

    async def due() -> bool:
        return True

    async def release() -> None:
        state["released"] += 1

    async def greedy_catch_up(**_kw: Any) -> int:
        # A backlog that holds the catch-up past the whole pass budget, whatever deadline it was given.
        time.sleep(state["catch_up_seconds"])
        return 0

    async def retention() -> dict[str, int]:
        return {"ctem_signal_unmatched_days": 0}

    async def recheck(_db: Any, **_kw: Any) -> dict[str, int]:
        state["rechecks"] += 1
        return {}

    monkeypatch.setattr(passes, "_paused", not_paused)
    monkeypatch.setattr(case_sweep, "sweep_due", due)
    monkeypatch.setattr(case_sweep, "release_sweep_slot", release)
    monkeypatch.setattr(ctem_case_routing, "catch_up", greedy_catch_up)
    monkeypatch.setattr(coordination_retention, "effective_coordination_retention", retention)
    monkeypatch.setattr(parked_recheck, "recheck_parked", recheck)
    monkeypatch.setattr(database, "async_session", lambda: _Session())
    _steps(monkeypatch, state["ran"])
    return state


async def test_a_catch_up_that_spends_the_budget_still_lets_one_sweep_step_run(world: dict[str, Any]) -> None:
    started = time.monotonic()
    await passes._case_sweep(started + 0.05)
    assert len(world["ran"]) == 1
    # #6628: the parked recheck never runs in the sweep.
    assert world["rechecks"] == 0
    # The sweep stopped past its deadline after its one step: the slot is given back for the next cycle.
    assert world["released"] == 1


async def test_over_one_call_per_step_every_sweep_step_runs(world: dict[str, Any], redis: _Redis) -> None:
    for _ in case_sweep.SWEEP_STEPS:
        await passes._case_sweep(time.monotonic() + 0.05)
    ran = {"merge first": "merge", "repair": "labels"}
    # The SLA step is inline (a query on the fake session), so no stub records it; the merge step records
    # two calls ("merge first") and the labels step two (#4213: "repair"): one step per call over the steps.
    assert {ran.get(name, name) for name in world["ran"]} == set(case_sweep.SWEEP_STEPS) - {"sla"}
    assert len(world["ran"]) == len(case_sweep.SWEEP_STEPS) + 1
    # #7486: the call that ran the last step completed the round, and kept the slot.
    assert world["released"] == len(case_sweep.SWEEP_STEPS) - 1


async def test_a_sweep_given_min_steps_runs_them_past_its_deadline(
    monkeypatch: pytest.MonkeyPatch, redis: _Redis
) -> None:
    ran: list[str] = []
    _steps(monkeypatch, ran)
    counts = await case_sweep.sweep(
        _Db(), events=pending_events.PendingEvents(), deadline=time.monotonic() - 1, min_steps=1
    )  # type: ignore[arg-type]
    assert ran == ["opening"]
    assert counts["steps_done"] == 1 and counts["stopped_at_step"] == case_sweep.SWEEP_STEPS.index("owners")
    # Without min_steps a sweep past its deadline still runs nothing (#4063 unchanged).
    ran.clear()
    counts = await case_sweep.sweep(_Db(), events=pending_events.PendingEvents(), deadline=time.monotonic() - 1)  # type: ignore[arg-type]
    assert ran == [] and counts["steps_done"] == 0


async def test_catch_up_with_a_past_deadline_returns_without_work(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.core import database
    from app.services.ctem.cases import case_routing as routing

    def no_session() -> Any:
        raise AssertionError("a catch-up past its deadline opens no session")

    monkeypatch.setattr(database, "async_session", no_session)
    outcome: dict[str, int] = {}
    assert await routing.catch_up(deadline=time.monotonic() - 1, outcome=outcome) == 0
    assert outcome == {"planned": 0, "left": 0}


async def test_a_forced_step_reads_a_short_floor_past_the_deadline_and_an_unforced_one_the_deadline(
    monkeypatch: pytest.MonkeyPatch, redis: _Redis
) -> None:
    from app.services.ctem.cases import case_drift_declared as drift

    seen: list[float | None] = []

    async def declared(*_a: Any, deadline: float | None = None, **_k: Any) -> int:
        seen.append(deadline)
        return 0

    ran: list[str] = []
    _steps(monkeypatch, ran)
    monkeypatch.setattr(drift, "close_declared_drift_cases", declared)
    # The cursor names 'declared' as the next step, so it is the forced one.
    await case_sweep._write_sweep_step(case_sweep.SWEEP_STEPS.index("declared"), "next")
    past = time.monotonic() - 1
    started = time.monotonic()
    counts = await case_sweep.sweep(_Db(), events=pending_events.PendingEvents(), deadline=past, min_steps=1)  # type: ignore[arg-type]
    assert counts["steps_done"] == 1
    assert seen and seen[0] is not None
    assert started + case_sweep.FORCED_STEP_SECONDS - 1 <= seen[0] <= time.monotonic() + case_sweep.FORCED_STEP_SECONDS
    assert case_sweep.FORCED_STEP_SECONDS < pass_budget.PASS_GRACE_SECONDS
    # Within the budget the step reads the sweep's own deadline.
    seen.clear()
    redis.kv.clear()
    await case_sweep._write_sweep_step(case_sweep.SWEEP_STEPS.index("declared"), "next")
    future = time.monotonic() + 60
    await case_sweep.sweep(_Db(), events=pending_events.PendingEvents(), deadline=future, min_steps=1)  # type: ignore[arg-type]
    assert seen == [future]


async def test_a_complete_sweep_counts_every_step(monkeypatch: pytest.MonkeyPatch, redis: _Redis) -> None:
    ran: list[str] = []
    _steps(monkeypatch, ran)
    counts = await case_sweep.sweep(_Db(), events=pending_events.PendingEvents(), deadline=time.monotonic() + 60)  # type: ignore[arg-type]
    assert counts["steps_done"] == len(case_sweep.SWEEP_STEPS) and "stopped_at_step" not in counts


async def test_a_complete_sweep_with_nothing_to_do_is_still_logged(
    monkeypatch: pytest.MonkeyPatch, world: dict[str, Any], caplog: Any
) -> None:
    from app.services.ctem.cases import cases_store as ctem_cases_store
    from app.services.ctem.cases import decision_due
    from app.services.ctem.decisions import decision_groups as ctem_decision_groups
    from app.services.ctem.validation import retest_launches as ctem_retest_launches

    async def idle(*_a: Any, **_k: Any) -> dict[str, int]:
        return {"opened": 0, "steps_done": len(case_sweep.SWEEP_STEPS)}

    async def nothing(*_a: Any, **_k: Any) -> int:
        return 0

    monkeypatch.setattr(case_sweep, "sweep", idle)
    # The passes after a complete sweep, idle too.
    monkeypatch.setattr(ctem_cases_store, "cancel_orphaned_close_work", nothing)
    monkeypatch.setattr(ctem_cases_store, "answer_orphaned_evidence_requests", nothing)
    monkeypatch.setattr(ctem_decision_groups, "consolidate", nothing)
    monkeypatch.setattr(decision_due, "follow_open", nothing)
    monkeypatch.setattr(ctem_decision_groups, "prune_open_groups", nothing)
    monkeypatch.setattr(ctem_retest_launches, "fold_open_launches", nothing)
    world["catch_up_seconds"] = 0.0
    with caplog.at_level(logging.INFO, logger=passes.logger.name):
        await passes._case_sweep(time.monotonic() + 5)
    assert any(
        "CTEM case sweep:" in r.getMessage() and f"'steps_done': {len(case_sweep.SWEEP_STEPS)}" in r.getMessage()
        for r in caplog.records
    )


async def test_a_sweep_stopped_before_its_first_step_is_logged(
    monkeypatch: pytest.MonkeyPatch, world: dict[str, Any], caplog: Any
) -> None:
    async def stopped_at_zero(*_a: Any, **_k: Any) -> dict[str, int]:
        return {"opened": 0, "stopped_at_step": 0, "steps_done": 0}

    monkeypatch.setattr(case_sweep, "sweep", stopped_at_zero)
    world["catch_up_seconds"] = 0.0
    with caplog.at_level(logging.INFO, logger=passes.logger.name):
        await passes._case_sweep(time.monotonic() + 5)
    assert any(
        "CTEM case sweep:" in r.getMessage() and "'stopped_at_step': 0" in r.getMessage() for r in caplog.records
    )
