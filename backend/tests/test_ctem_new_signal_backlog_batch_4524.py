# SPDX-License-Identifier: Apache-2.0

"""#4524 slice 4: on a backlog the drain decides in small batches, never one batch the prefetch eats whole.

On ctem.one (build 9f6682f) a pass that grew its batch to ~400 rows spent 54 s of its 60 s budget preparing
184 of them and decided 63 in the decision reserve; a pass of 10-row batches decided 201 in the same budget.
While the backlog is high the batch is capped at ``RECHECK_NEW_BACKLOG_BATCH``; below it nothing changes.
"""

from __future__ import annotations

from typing import Any

import pytest

from app.services.ctem.scoping import scope_gate_store as store


@pytest.fixture(autouse=True)
def _fresh(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(store, "_new_backlog", None)
    monkeypatch.setattr(store, "_previous_new_pass", None)


class _Db:
    async def commit(self) -> None:
        return None


def test_the_backlog_batch_is_smaller_than_a_whole_batch() -> None:
    assert store.DECIDE_CHECKPOINT_ROWS <= store.RECHECK_NEW_BACKLOG_BATCH < store.RECHECK_NEW_BATCH


@pytest.mark.parametrize(
    ("backlog", "size", "expected"),
    [
        (None, 500, 500),
        (store.RECHECK_NEW_BACKLOG_ROWS, 500, 500),
        (store.RECHECK_NEW_BACKLOG_ROWS + 1, 500, store.RECHECK_NEW_BACKLOG_BATCH),
        (store.RECHECK_NEW_BACKLOG_ROWS + 1, store.DECIDE_CHECKPOINT_ROWS, store.DECIDE_CHECKPOINT_ROWS),
    ],
)
def test_backlog_batch_caps_only_on_a_backlog(
    monkeypatch: pytest.MonkeyPatch, backlog: int | None, size: int, expected: int
) -> None:
    monkeypatch.setattr(store, "_new_backlog", backlog)
    assert store.backlog_batch(size) == expected


@pytest.mark.parametrize(("counted", "expected"), [(store.RECHECK_NEW_BACKLOG_ROWS + 1, None), (12, 500)])
async def test_drain_new_selects_backlog_batches_from_the_count_of_this_pass(
    monkeypatch: pytest.MonkeyPatch, counted: int, expected: int | None
) -> None:
    async def _count(_db: Any, **_kw: Any) -> int:
        return counted

    batches: list[int] = []

    async def _recheck(_db: Any, *, batch: int, progress: Any, **_kw: Any) -> dict[str, int]:
        batches.append(batch)
        progress.selected += batch
        return {"to_validate": 1}  # short batch: the pass ends after one

    monkeypatch.setattr(store, "count_new_backlog", _count)
    monkeypatch.setattr(store, "recheck_new", _recheck)
    progress = store.LookupRetryProgress()
    await store.drain_new(_Db(), batch=500, progress=progress)  # type: ignore[arg-type]
    want = store.RECHECK_NEW_BACKLOG_BATCH if expected is None else expected
    assert batches == [want]
    assert progress.batch == want
    assert progress.phases["batch"] == want


async def test_a_pass_after_a_short_one_never_grows_past_the_backlog_batch(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _count(_db: Any, **_kw: Any) -> int:
        return store.RECHECK_NEW_BACKLOG_ROWS + 1

    batches: list[int] = []

    async def _recheck(_db: Any, *, batch: int, progress: Any, **_kw: Any) -> dict[str, int]:
        batches.append(batch)
        progress.selected += batch
        return {"to_validate": batch - 1, "deferred": 1}

    monkeypatch.setattr(store, "count_new_backlog", _count)
    monkeypatch.setattr(store, "recheck_new", _recheck)
    # The last pass decided 201 of 210 rows: the adaptive batch would be 402.
    monkeypatch.setattr(
        store, "_previous_new_pass", store.LookupRetryProgress(selected=210, committed={"watchlist": 201}, batch=10)
    )
    await store.drain_new(_Db(), batch=500, progress=store.LookupRetryProgress())  # type: ignore[arg-type]
    assert batches == [store.RECHECK_NEW_BACKLOG_BATCH]


# ── slice 5 ──────────────────────────────────────────────────────────────────


def test_the_backlog_batch_is_decided_inside_the_reserve() -> None:
    """Invariant: a backlog batch prepared at the reserve's edge is decided whole, none rotated back."""
    assert store.RECHECK_NEW_BACKLOG_BATCH == 25
    assert store.RECHECK_NEW_BACKLOG_BATCH * store.DECIDE_SECONDS_PER_ROW <= store.DECIDE_RESERVE_SECONDS


@pytest.mark.parametrize(
    ("rows", "expected"),
    [(0, store.DECIDE_RESERVE_SECONDS), (25, store.DECIDE_RESERVE_SECONDS), (100, 10.0), (500, 50.0)],
)
def test_decide_reserve_grows_with_the_rows_of_a_large_batch(rows: int, expected: float) -> None:
    assert store.decide_reserve(rows) == pytest.approx(expected)


def test_decide_reserve_keeps_half_the_time_left_for_the_prefetch() -> None:
    # 100 rows, 9 s left after the profile: 4.5 s would be half, the fixed reserve wins (5 s).
    assert store.decide_reserve(100, 9.0) == pytest.approx(store.DECIDE_RESERVE_SECONDS)
    # 100 rows, 60 s left: the 10 s the rows need, the prefetch keeps 50 s.
    assert store.decide_reserve(100, 60.0) == pytest.approx(10.0)
    # 500 rows, 20 s left: never more than half, the prefetch keeps 10 s.
    assert store.decide_reserve(500, 20.0) == pytest.approx(10.0)


async def test_the_first_pass_after_a_restart_drains_backlog_batches(monkeypatch: pytest.MonkeyPatch) -> None:
    """No previous pass (a rollout): on a backlog the first pass never selects the whole 500-row batch."""

    async def _count(_db: Any, **_kw: Any) -> int:
        return store.RECHECK_NEW_BACKLOG_ROWS + 1

    batches: list[int] = []

    async def _recheck(_db: Any, *, batch: int, progress: Any, **_kw: Any) -> dict[str, int]:
        batches.append(batch)
        progress.selected += batch
        return {"to_validate": batch} if len(batches) < 3 else {"to_validate": 1}

    monkeypatch.setattr(store, "count_new_backlog", _count)
    monkeypatch.setattr(store, "recheck_new", _recheck)
    await store.drain_new(_Db(), batch=500, progress=store.LookupRetryProgress())  # type: ignore[arg-type]
    # A second pass after one that decided 51 rows in 25-row batches: the adaptive size is 50, still capped.
    await store.drain_new(_Db(), batch=500, progress=store.LookupRetryProgress())  # type: ignore[arg-type]
    assert batches and max(batches) == store.RECHECK_NEW_BACKLOG_BATCH


async def test_the_lookup_retry_takes_a_slot_only_on_a_backlog(monkeypatch: pytest.MonkeyPatch) -> None:
    taken: list[tuple[str, int]] = []
    slots: set[str] = set()

    class _Redis:
        async def set(self, key: str, _value: str, *, nx: bool, ex: int) -> bool:
            taken.append((key, ex))
            if key in slots:
                return False
            slots.add(key)
            return True

    async def _client() -> _Redis:
        return _Redis()

    import app.core.redis as redis_mod

    monkeypatch.setattr(redis_mod, "redis_client", _client)
    monkeypatch.setattr(store, "_new_backlog", 0)
    assert [await store.lookup_retry_due() for _ in range(3)] == [True, True, True]
    assert taken == []
    monkeypatch.setattr(store, "_new_backlog", store.RECHECK_NEW_BACKLOG_ROWS + 1)
    assert [await store.lookup_retry_due() for _ in range(3)] == [True, False, False]
    assert taken[0] == ("ctem:signals:lookup-retry", store.LOOKUP_RETRY_BACKLOG_SECONDS)


async def test_the_lookup_retry_runs_every_cycle_without_redis(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _broken() -> Any:
        raise RuntimeError("no redis")

    import app.core.redis as redis_mod

    monkeypatch.setattr(redis_mod, "redis_client", _broken)
    monkeypatch.setattr(store, "_new_backlog", store.RECHECK_NEW_BACKLOG_ROWS + 1)
    assert await store.lookup_retry_due() is True


def test_the_subject_index_is_declared_on_the_model() -> None:
    from app.models.ctem_signal import CtemSignal

    names = {index.name for index in CtemSignal.__table__.indexes}
    # #6359: the subject index ends in ``id``, so the batch's per-subject ``ORDER BY id LIMIT`` stops early.
    assert "ix_ctem_signals_org_subject_id" in names
