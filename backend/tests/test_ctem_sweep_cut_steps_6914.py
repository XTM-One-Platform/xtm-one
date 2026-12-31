# SPDX-License-Identifier: Apache-2.0

"""#6914: a sweep whose last step was cut is not complete, and a cut step goes on where it stopped.

* every step that says it was cut keeps the sweep's cursor on it, whichever it is;
* the three passes of the ``retired`` step share one deadline: the step goes on at the pass it was cut in;
* the place is kept once the step is committed, never before;
* no Redis, or a place nobody can read: the step starts from its first case.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from collections.abc import Callable
from typing import Any

import pytest

from app.services.ctem.cases import acceptance_close
from app.services.ctem.cases import case_asset_retire as ctem_case_asset_retire
from app.services.ctem.cases import case_unaffected_close as ctem_case_unaffected_close
from app.services.ctem.core import sweep_round as rounds
from app.services.ctem.scheduling import case_sweep
from app.services.ctem.scoping import pending_events
from tests.test_ctem_pass_deadlines_4063 import _Clock, _Db, _Redis, _steps
from tests.test_ctem_pass_deadlines_4063 import clock as clock
from tests.test_ctem_pass_deadlines_4063 import redis as redis

CURSOR = case_sweep.SWEEP_STEP_KEY.format(vertical="cyber")
PLACE = rounds.PLACE_KEY.format(vertical="cyber", step="retired")
RETIRED = case_sweep.SWEEP_STEPS.index("retired")
SEVEN = uuid.UUID(int=7)


def _passes(monkeypatch: pytest.MonkeyPatch, seen: list[tuple[str, uuid.UUID | None]], cut: str | None = None) -> None:
    """The passes of the retired step, each recorded with where it starts; the one named *cut* stops after SEVEN."""

    def one(name: str) -> Callable[..., Any]:
        async def run(*_a: Any, run: rounds.PassRun, **_k: Any) -> int:
            seen.append((name, run.after))
            if name == cut:
                run.after, run.cut = SEVEN, True
            return 0

        return run

    monkeypatch.setattr(ctem_case_asset_retire, "close_retired_asset_cases", one("assets"))
    monkeypatch.setattr(ctem_case_unaffected_close, "close_unaffected_patch_cases", one("unaffected"))
    monkeypatch.setattr(acceptance_close, "close_fixed_acceptances", one("accepted"))


async def _sweep(db: Any = None, deadline: float | None = 60) -> dict[str, int]:
    # On the clock the sweep reads: a test that takes the ``clock`` fixture moves it.
    at = None if deadline is None else case_sweep.time.monotonic() + deadline
    session: Any = db or _Db()
    return await case_sweep.sweep(session, events=pending_events.PendingEvents(), deadline=at)


async def test_a_retired_step_run_last_and_cut_is_gone_on_with_at_the_next_cycle(
    monkeypatch: pytest.MonkeyPatch, redis: _Redis
) -> None:
    redis.kv[CURSOR] = f"{RETIRED + 1}:next"
    seen: list[tuple[str, uuid.UUID | None]] = []
    ran: list[str] = []
    _steps(monkeypatch, ran)
    _passes(monkeypatch, seen, cut="unaffected")
    counts = await _sweep()
    # Thirteen steps ran, yet the sweep is not complete: the pass history keeps it partial.
    assert counts["stopped_at_step"] == RETIRED and counts["steps_done"] == len(case_sweep.SWEEP_STEPS)
    assert redis.kv[CURSOR] == f"{RETIRED}:next" and redis.kv[PLACE] == f"1:{SEVEN}"
    # The accepted cases wait for the pass before them.
    assert seen == [("assets", None), ("unaffected", None)]

    seen.clear()
    _passes(monkeypatch, seen)
    counts = await _sweep()
    assert seen == [("unaffected", SEVEN), ("accepted", None)]
    # #7486: the round owed that step only.
    assert "stopped_at_step" not in counts and counts["steps_done"] == 1
    assert counts["round_steps_done"] == len(case_sweep.SWEEP_STEPS)
    assert not {CURSOR, PLACE, rounds.ROUND_KEY.format(vertical="cyber")} & set(redis.kv)

    seen.clear()
    await _sweep()
    assert seen == [("assets", None), ("unaffected", None), ("accepted", None)]


async def test_a_step_cut_then_followed_by_the_others_goes_on_in_the_sweep_that_ends_with_it(
    monkeypatch: pytest.MonkeyPatch, redis: _Redis
) -> None:
    redis.kv[CURSOR] = f"{RETIRED}:next"
    seen: list[tuple[str, uuid.UUID | None]] = []
    _steps(monkeypatch, [])
    _passes(monkeypatch, seen, cut="accepted")
    counts = await case_sweep.sweep(
        _Db(), events=pending_events.PendingEvents(), deadline=time.monotonic() - 1, min_steps=1
    )  # type: ignore[arg-type]
    assert counts["stopped_at_step"] == RETIRED + 1 and redis.kv[PLACE] == f"2:{SEVEN}"
    seen.clear()
    _passes(monkeypatch, seen)
    assert "stopped_at_step" not in await _sweep()
    assert seen == [("accepted", SEVEN)] and PLACE not in redis.kv


async def test_a_pass_that_ends_its_list_past_the_deadline_is_not_cut(
    monkeypatch: pytest.MonkeyPatch, redis: _Redis, clock: _Clock
) -> None:
    redis.kv[CURSOR] = f"{RETIRED + 1}:next"
    _steps(monkeypatch, [])
    _passes(monkeypatch, [])

    async def slow(*_a: Any, **_k: Any) -> int:
        clock.advance(20)
        return 0

    monkeypatch.setattr(acceptance_close, "close_fixed_acceptances", slow)
    assert "stopped_at_step" not in await _sweep(deadline=10)
    assert CURSOR not in redis.kv


@pytest.mark.parametrize(
    ("step", "target"),
    [
        ("declared", "app.services.ctem.cases.case_drift_declared.close_declared_drift_cases"),
        ("merge", "app.services.ctem.cases.duplicate_merge.merge_open_duplicates"),
        ("data context", "app.services.ctem.scheduling.case_sweep._sweep_data_context"),
        ("titles", "app.services.ctem.cases.case_title_count.recount_open_titles"),
    ],
)
async def test_every_bounded_step_cut_keeps_the_sweep_open(
    monkeypatch: pytest.MonkeyPatch, redis: _Redis, step: str, target: str
) -> None:
    index = case_sweep.SWEEP_STEPS.index(step)
    redis.kv[CURSOR] = f"{(index + 1) % len(case_sweep.SWEEP_STEPS)}:next"
    _steps(monkeypatch, [])
    _passes(monkeypatch, [])

    async def cut(*_a: Any, run: rounds.PassRun, **_k: Any) -> int:
        run.cut = True
        return 0

    monkeypatch.setattr(target, cut)
    counts = await _sweep()
    assert counts["stopped_at_step"] == index and redis.kv[CURSOR] == f"{index}:next"


async def test_a_step_cancelled_before_its_commit_keeps_the_place_it_had(
    monkeypatch: pytest.MonkeyPatch, redis: _Redis
) -> None:
    before = f"1:{uuid.UUID(int=3)}"
    redis.kv.update({CURSOR: f"{RETIRED}:next", PLACE: before})
    _steps(monkeypatch, [])
    _passes(monkeypatch, [], cut="unaffected")

    class _Cancelled(_Db):
        async def commit(self) -> None:
            raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await _sweep(_Cancelled())
    # The closes of the step were rolled back: the cases after the old place are read again.
    assert redis.kv[PLACE] == before


async def test_a_call_without_a_deadline_reads_everything_and_leaves_the_place(
    monkeypatch: pytest.MonkeyPatch, redis: _Redis
) -> None:
    redis.kv[PLACE] = f"2:{SEVEN}"
    seen: list[tuple[str, uuid.UUID | None]] = []
    _steps(monkeypatch, [])
    _passes(monkeypatch, seen)
    await _sweep(deadline=None)
    assert seen == [("assets", None), ("unaffected", None), ("accepted", None)]
    assert redis.kv[PLACE] == f"2:{SEVEN}"


@pytest.mark.parametrize("kept", ["", "one:two", "1", "9:", f"-1:{SEVEN}", "1:not-a-case", b"\xff"])
async def test_an_unreadable_place_starts_the_step_from_its_first_case(
    monkeypatch: pytest.MonkeyPatch, redis: _Redis, kept: Any
) -> None:
    redis.kv[PLACE] = kept
    seen: list[tuple[str, uuid.UUID | None]] = []
    _steps(monkeypatch, [])
    _passes(monkeypatch, seen)
    await _sweep()
    names = [name for name, _after in seen]
    assert names == (["unaffected", "accepted"] if kept == "1" else ["assets", "unaffected", "accepted"])
    assert all(after is None for _name, after in seen)


async def test_without_redis_the_step_starts_from_its_first_case(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.core import redis as redis_module

    async def down() -> Any:
        raise ConnectionError("no Redis")

    monkeypatch.setattr(redis_module, "redis_client", down)
    seen: list[tuple[str, uuid.UUID | None]] = []
    _steps(monkeypatch, [])
    _passes(monkeypatch, seen, cut="unaffected")
    for _ in range(2):
        counts = await _sweep()
        assert counts["stopped_at_step"] == RETIRED
    assert seen == [("assets", None), ("unaffected", None)] * 2


async def test_a_round_that_ended_waits_for_the_sweep_to_complete(
    monkeypatch: pytest.MonkeyPatch, redis: _Redis
) -> None:
    """Started again at once, a long round would take the time of the other steps and no sweep would complete."""
    redis.kv.update({CURSOR: f"{RETIRED}:next", PLACE: f"2:{SEVEN}"})
    seen: list[tuple[str, uuid.UUID | None]] = []
    _steps(monkeypatch, [])
    _passes(monkeypatch, seen)
    counts = await case_sweep.sweep(
        _Db(), events=pending_events.PendingEvents(), deadline=time.monotonic() - 1, min_steps=1
    )  # type: ignore[arg-type]
    assert counts["stopped_at_step"] == RETIRED + 1 and seen == [("accepted", SEVEN)]
    # The other steps have the whole of the next sweep, which completes and starts a new round.
    assert "stopped_at_step" not in await _sweep()
    assert seen == [("accepted", SEVEN)] and PLACE not in redis.kv
    await _sweep()
    assert [name for name, _after in seen[1:]] == ["assets", "unaffected", "accepted"]
