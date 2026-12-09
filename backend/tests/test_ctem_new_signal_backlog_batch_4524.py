# SPDX-License-Identifier: Apache-2.0

"""#4524 slice 4: on a backlog the drain decides in small batches, never one batch the prefetch eats whole.

On ctem.one (build 9f6682f) a pass that grew its batch to ~400 rows spent 54 s of its 60 s budget preparing
184 of them and decided 63 in the decision reserve; a pass of 10-row batches decided 201 in the same budget.
While the backlog is high the batch is capped at ``RECHECK_NEW_BACKLOG_BATCH``; below it nothing changes.
"""

from __future__ import annotations

from typing import Any

import pytest

from app.services import ctem_scope_gate_store as store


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
