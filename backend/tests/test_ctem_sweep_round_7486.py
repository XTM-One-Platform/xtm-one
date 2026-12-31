# SPDX-License-Identifier: Apache-2.0

"""#7486: a round of the case sweep runs each step once, in however many sweeps, and is forgotten after one cadence."""

from __future__ import annotations

import asyncio
import time
from collections import Counter
from typing import Any

import pytest

from app.services.ctem.cases import case_drift_declared, sweep_pace
from app.services.ctem.core import sweep_round
from app.services.ctem.scheduling import case_sweep
from app.services.ctem.scoping import pending_events
from tests.test_ctem_pass_deadlines_4063 import _Clock, _Db, _Redis, _steps
from tests.test_ctem_pass_deadlines_4063 import clock as clock
from tests.test_ctem_pass_deadlines_4063 import redis as redis

CURSOR = case_sweep.SWEEP_STEP_KEY.format(vertical="cyber")
ROUND = sweep_round.ROUND_KEY.format(vertical="cyber")
STEPS = case_sweep.SWEEP_STEPS
#: What the stubs record beside the steps, and the step nothing records.
BESIDE, UNSEEN = {"merge first", "repair"}, {"sla"}


async def _sweep(clock: _Clock | None = None, seconds: float = 60) -> dict[str, Any]:
    db: Any = _Db()
    at = (clock.now if clock else time.monotonic()) + seconds
    return await case_sweep.sweep(db, events=pending_events.PendingEvents(), deadline=at)


async def test_a_round_of_several_sweeps_runs_each_step_once(
    monkeypatch: pytest.MonkeyPatch, redis: _Redis, clock: _Clock
) -> None:
    ran: list[str] = []
    _steps(monkeypatch, ran, clock, slow={"retired": 15, "labels": 15, "titles": 15})
    done = []
    for _ in range(len(STEPS)):
        counts = await _sweep(clock, 10)
        done.append((counts["steps_done"], counts["round_steps_done"]))
        if "stopped_at_step" not in counts:
            break
    assert Counter(n for n in ran if n not in BESIDE) == Counter(set(STEPS) - UNSEEN)
    # Each slow step ends a sweep: three, and no fourth to run the first steps again.
    assert done == [(3, 3), (4, 7), (6, 13)]
    assert not {CURSOR, ROUND} & set(redis.kv), "the next round owes every step"
    ran.clear()
    _steps(monkeypatch, ran)
    assert (await _sweep(clock))["steps_done"] == len(STEPS)
    assert set(ran) - BESIDE == set(STEPS) - UNSEEN


async def test_an_abandoned_round_is_forgotten_one_cadence_after_its_start(
    monkeypatch: pytest.MonkeyPatch, redis: _Redis, clock: _Clock
) -> None:
    kept: list[tuple[str, int | None]] = []
    put = redis.set

    async def recorded(key: str, value: Any, nx: bool = False, ex: int | None = None) -> bool:
        kept.append((key, ex))
        return await put(key, value, nx=nx, ex=ex)

    monkeypatch.setattr(redis, "set", recorded)
    ran: list[str] = []
    _steps(monkeypatch, ran, clock, slow={"retired": 15})
    await _sweep(clock, 10)
    assert redis.kv[ROUND].partition("|")[2] == "opening,owners,retired"
    lasts = [ex for key, ex in kept if key == ROUND]
    assert all(ex is not None and 0 < ex <= sweep_pace.sweep_seconds() for ex in lasts)
    # A step that ends later never makes the round last longer.
    started = float(redis.kv[ROUND].partition("|")[0])
    old = sweep_round.SweepRound(time.time() - 1000, {"opening"})
    await sweep_round.keep_round("cyber", old, seconds=3600)
    assert 2590 <= (kept[-1][1] or 0) <= 2600 and started > old.started
    await sweep_round.keep_round("cyber", old, seconds=900)
    assert ROUND not in redis.kv
    # Forgotten, the round starts again at the cursor with every step.
    assert redis.kv[CURSOR] == f"{STEPS.index('declared')}:next"
    ran.clear()
    _steps(monkeypatch, ran)
    counts = await _sweep(clock)
    assert ran[0] == "declared" and ran[-1] == "retired" and counts["steps_done"] == len(STEPS)


@pytest.mark.parametrize("kept", ["", "x|opening", b"\xff"])
async def test_a_round_nobody_can_read_owes_every_step(
    monkeypatch: pytest.MonkeyPatch, redis: _Redis, kept: Any
) -> None:
    redis.kv.update({CURSOR: "3:next", ROUND: kept})
    _steps(monkeypatch, [])
    assert (await _sweep())["steps_done"] == len(STEPS)


async def test_the_steps_of_a_round_without_a_cursor_are_owed_again(
    monkeypatch: pytest.MonkeyPatch, redis: _Redis
) -> None:
    """The sweep that ended the round was stopped between its two deletes."""
    redis.kv[ROUND] = f"{time.time()}|{','.join(STEPS)}"
    _steps(monkeypatch, [])
    assert (await _sweep())["steps_done"] == len(STEPS) and not {CURSOR, ROUND} & set(redis.kv)


async def test_a_step_cancelled_twice_ends_its_round_without_running_the_others_again(
    monkeypatch: pytest.MonkeyPatch, redis: _Redis
) -> None:
    async def stuck(*_a: Any, **_k: Any) -> int:
        raise asyncio.CancelledError

    ran: list[str] = []
    _steps(monkeypatch, ran)
    monkeypatch.setattr(case_drift_declared, "close_declared_drift_cases", stuck)
    for _ in range(2):  # Cancelled inside it, then run last and cancelled again.
        with pytest.raises(asyncio.CancelledError):
            await _sweep()
    assert Counter(n for n in ran if n not in BESIDE) == Counter(set(STEPS) - UNSEEN - {"declared"})
    ran.clear()
    counts = await _sweep()
    assert ran == [] and counts["skipped_step"] == STEPS.index("declared")
    assert (counts["steps_done"], counts["round_steps_done"]) == (0, len(STEPS) - 1)
    # The next round runs it from the start.
    _steps(monkeypatch, ran)
    assert (await _sweep())["steps_done"] == len(STEPS) and "declared" in ran


async def test_a_step_cancelled_once_committed_is_done(monkeypatch: pytest.MonkeyPatch, redis: _Redis) -> None:
    redis.kv.update({CURSOR: f"{STEPS.index('owners')}:running", ROUND: f"{time.time()}|opening,owners"})
    ran: list[str] = []
    _steps(monkeypatch, ran)
    counts = await _sweep()
    assert "owners" not in ran and ran[0] == "retired" and counts["steps_done"] == len(STEPS) - 2
