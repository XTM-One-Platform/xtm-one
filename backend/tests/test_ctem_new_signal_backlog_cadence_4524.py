# SPDX-License-Identifier: Apache-2.0

"""#4524: the new-signal recheck drained ~50 rows a pass, one pass every 90 s, under the intake.

On a production platform a backlog of ~20,000 ``new`` rows drained at ~1,500 decided an hour while
1,000-1,700 an hour came in: a 90 s slot, a 20 s budget, and a batch that jumped back to 500 rows
after every pass that decided all it selected (the next one then prepared 500 rows and decided ~50).
Now, while the rows past the grace exceed ``RECHECK_NEW_BACKLOG_ROWS``:

- the slot is ``RECHECK_NEW_BACKLOG_SECONDS`` (the drain runs every cycle of the loop), 90 s below it;
- the drain pass alone runs on ``RECHECK_NEW_BACKLOG_BUDGET_SECONDS``; every other pass keeps its budget;
- the batch grows from what the last pass decided whole, never straight back to the full batch.
"""

from __future__ import annotations

from typing import Any

import pytest

from app.services.ctem.scheduling import background_passes as passes
from app.services.ctem.scheduling import pass_budget
from app.services.ctem.scheduling import pass_runs as ctem_pass_runs
from app.services.ctem.scoping import scope_gate_store as store


class _Nested:
    async def __aenter__(self) -> _Nested:
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False


class _Count:
    """A session whose bounded count answers *rows* (capped by the statement's own limit)."""

    def __init__(self, rows: int, fail: bool = False) -> None:
        self.rows = rows
        self.fail = fail
        self.statements: list[Any] = []

    async def execute(self, statement: Any) -> Any:
        self.statements.append(statement)
        if self.fail:
            raise RuntimeError("database down")
        inner = statement.get_final_froms()[0].element
        limit = int(inner._limit_clause.value)
        answer = min(self.rows, limit)

        class _Result:
            def scalar_one(self) -> int:
                return answer

        return _Result()

    def begin_nested(self) -> _Nested:
        return _Nested()


@pytest.fixture(autouse=True)
def _fresh(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(store, "_new_backlog", None)
    monkeypatch.setattr(store, "_previous_new_pass", None)


async def test_the_backlog_count_is_bounded_and_never_raises() -> None:
    cap = store.RECHECK_NEW_BACKLOG_ROWS
    assert await store.count_new_backlog(_Count(20_000)) == cap + 1  # type: ignore[arg-type]
    assert await store.count_new_backlog(_Count(12)) == 12  # type: ignore[arg-type]
    assert await store.count_new_backlog(_Count(0, fail=True)) is None  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("backlog", "cadence", "high"),
    [
        (None, store.RECHECK_NEW_SECONDS, False),
        (0, store.RECHECK_NEW_SECONDS, False),
        (store.RECHECK_NEW_BACKLOG_ROWS, store.RECHECK_NEW_SECONDS, False),
        (store.RECHECK_NEW_BACKLOG_ROWS + 1, store.RECHECK_NEW_BACKLOG_SECONDS, True),
    ],
)
def test_the_slot_and_budget_follow_the_backlog(
    monkeypatch: pytest.MonkeyPatch, backlog: int | None, cadence: int, high: bool
) -> None:
    monkeypatch.setattr(store, "_new_backlog", backlog)
    assert store.new_backlog_high() is high
    assert store.new_recheck_cadence() == cadence
    budget = store.new_recheck_budget(pass_budget.PASS_BUDGET_SECONDS)
    assert budget == (store.RECHECK_NEW_BACKLOG_BUDGET_SECONDS if high else pass_budget.PASS_BUDGET_SECONDS)


def test_the_backlog_slot_lets_the_drain_run_every_cycle_of_the_loop() -> None:
    assert store.RECHECK_NEW_BACKLOG_SECONDS < passes.LOOP_SECONDS < store.RECHECK_NEW_SECONDS
    assert store.RECHECK_NEW_BACKLOG_BUDGET_SECONDS > store.RECHECK_NEW_BUDGET_SECONDS


async def test_recheck_new_due_takes_the_backlog_slot(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.core import redis as redis_module

    taken: list[int] = []

    class _Redis:
        async def set(self, key: str, value: str, *, nx: bool, ex: int) -> bool:
            assert key == "ctem:signals:recheck-new" and nx
            taken.append(ex)
            return True

    async def client() -> _Redis:
        return _Redis()

    monkeypatch.setattr(redis_module, "redis_client", client)
    assert await store.recheck_new_due()
    monkeypatch.setattr(store, "_new_backlog", store.RECHECK_NEW_BACKLOG_ROWS + 1)
    assert await store.recheck_new_due()
    monkeypatch.setattr(store, "_new_backlog", 3)
    assert await store.recheck_new_due()
    assert taken == [store.RECHECK_NEW_SECONDS, store.RECHECK_NEW_BACKLOG_SECONDS, store.RECHECK_NEW_SECONDS]


def test_only_the_new_signal_recheck_gets_the_longer_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(store, "_new_backlog", store.RECHECK_NEW_BACKLOG_ROWS + 1)
    assert passes.pass_budget("new-signal recheck") == store.RECHECK_NEW_BACKLOG_BUDGET_SECONDS
    for name, _call in passes.PASSES:
        if name != "new-signal recheck":
            assert passes.pass_budget(name) == pass_budget.PASS_BUDGET_SECONDS, name
    monkeypatch.setattr(store, "_new_backlog", 0)
    assert passes.pass_budget("new-signal recheck") == pass_budget.PASS_BUDGET_SECONDS


async def test_run_pass_hands_the_drain_its_backlog_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(store, "_new_backlog", store.RECHECK_NEW_BACKLOG_ROWS + 1)
    seen: dict[str, float] = {}

    async def _call(deadline: float) -> None:
        import time

        seen["left"] = deadline - time.monotonic()

    await passes.run_pass("new-signal recheck", _call)
    assert seen["left"] > pass_budget.PASS_BUDGET_SECONDS
    await passes.run_pass("case sweep", _call)
    assert seen["left"] <= pass_budget.PASS_BUDGET_SECONDS


async def test_drain_new_counts_the_backlog_and_keeps_deciding_for_the_backlog_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _count(_db: Any, **_kw: Any) -> int:
        return store.RECHECK_NEW_BACKLOG_ROWS + 1

    clock = {"t": 0.0}
    batches: list[int] = []

    async def _recheck(_db: Any, *, batch: int, progress: Any, **_kw: Any) -> dict[str, int]:
        batches.append(batch)
        clock["t"] += 15.0  # each full batch takes 15 s
        progress.selected += batch
        return {"to_validate": batch}

    class _Db:
        async def commit(self) -> None:
            return None

    monkeypatch.setattr(store, "count_new_backlog", _count)
    monkeypatch.setattr(store, "recheck_new", _recheck)
    progress = store.LookupRetryProgress()
    totals = await store.drain_new(
        _Db(),  # type: ignore[arg-type]
        batch=100,
        clock=lambda: clock["t"],
        progress=progress,
    )
    assert store.new_backlog_high()
    # 20 s alone stopped after two batches; the backlog budget keeps deciding to 60 s, in backlog-sized batches.
    assert batches == [store.RECHECK_NEW_BACKLOG_BATCH] * 4
    assert totals["to_validate"] == 4 * store.RECHECK_NEW_BACKLOG_BATCH


async def test_a_failed_count_keeps_the_last_one(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _none(_db: Any, **_kw: Any) -> None:
        return None

    async def _recheck(_db: Any, *, batch: int, **_kw: Any) -> dict[str, int]:
        return {}

    class _Db:
        async def commit(self) -> None:
            return None

    monkeypatch.setattr(store, "_new_backlog", store.RECHECK_NEW_BACKLOG_ROWS + 1)
    monkeypatch.setattr(store, "count_new_backlog", _none)
    monkeypatch.setattr(store, "recheck_new", _recheck)
    await store.drain_new(_Db(), progress=store.LookupRetryProgress())  # type: ignore[arg-type]
    assert store.new_backlog_high()


def test_the_batch_grows_from_what_a_whole_pass_decided() -> None:
    full = store.RECHECK_NEW_BATCH
    whole = store.LookupRetryProgress(selected=150, committed={"to_validate": 150}, batch=50)
    assert store._adaptive_batch(full, whole) == 100
    big = store.LookupRetryProgress(selected=900, committed={"to_validate": 900}, batch=400)
    assert store._adaptive_batch(full, big) == full
    # Not a drain pass (no batch recorded): the whole size, as before.
    assert store._adaptive_batch(full, store.LookupRetryProgress(selected=40, committed={"to_validate": 40})) == full


def test_the_pass_settings_say_the_cadence_it_runs_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(store, "_new_backlog", store.RECHECK_NEW_BACKLOG_ROWS + 1)
    high = ctem_pass_runs.new_signal_recheck_settings()
    assert high["cadence_seconds"] == store.RECHECK_NEW_BACKLOG_SECONDS
    assert high["budget_seconds"] == store.RECHECK_NEW_BACKLOG_BUDGET_SECONDS
    assert high["backlog_high"] is True
    assert high["backlog_rows"] == store.RECHECK_NEW_BACKLOG_ROWS + 1
    assert high["backlog_threshold"] == store.RECHECK_NEW_BACKLOG_ROWS
    monkeypatch.setattr(store, "_new_backlog", 0)
    low = ctem_pass_runs.new_signal_recheck_settings()
    assert low["cadence_seconds"] == store.RECHECK_NEW_SECONDS
    assert low["budget_seconds"] == min(store.RECHECK_NEW_BUDGET_SECONDS, pass_budget.PASS_BUDGET_SECONDS)
    assert low["backlog_high"] is False
    assert low["backlog_rows"] == 0
