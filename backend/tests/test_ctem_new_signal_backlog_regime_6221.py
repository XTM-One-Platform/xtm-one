# SPDX-License-Identifier: Apache-2.0

"""#6221 slice 3: the new-signal recheck sizing follows the backlog, not a fixed 1,000-row cliff.

On ctem.one a backlog of 506-567 rows (under ``RECHECK_NEW_BACKLOG_ROWS``) kept the small settings, a 20 s
budget every 90 s, and drained at 25-30 rows a minute while ``new`` grew from 82 to 829. Now:

- a pass that left more rows ``new`` than it decided hands the next pass the backlog budget and cadence;
- the backlog settings stay until the rows left are at most ``RECHECK_NEW_DRAINED_ROWS`` (hysteresis);
- the pass settings and the pass log say which settings ran and why.

Nothing is capped: the rows left stay ``new`` for the next pass.
"""

from __future__ import annotations

import logging
from typing import Any

import pytest

from app.services.ctem.scheduling import background_passes as passes
from app.services.ctem.scheduling import pass_budget
from app.services.ctem.scheduling import pass_runs as ctem_pass_runs
from app.services.ctem.scoping import scope_gate_store as store


@pytest.fixture(autouse=True)
def _fresh(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(store, "_new_backlog", None)
    monkeypatch.setattr(store, "_previous_new_pass", None)
    monkeypatch.setattr(store, "_backlog_regime", None)
    monkeypatch.setattr(store, "_backlog_reason", "")


def test_600_rows_with_fewer_decided_take_the_backlog_budget_and_cadence() -> None:
    assert store.RECHECK_NEW_BACKLOG_ROWS > 600  # the regime the fixed threshold left on the small settings
    assert store.settle_backlog_regime(600, 50) == ("backlog", "left_more_than_decided")
    assert store.new_backlog_high()
    assert store.new_recheck_cadence() == store.RECHECK_NEW_BACKLOG_SECONDS
    assert store.new_recheck_budget(pass_budget.PASS_BUDGET_SECONDS) == store.RECHECK_NEW_BACKLOG_BUDGET_SECONDS
    assert passes.pass_budget("new-signal recheck") == store.RECHECK_NEW_BACKLOG_BUDGET_SECONDS


def test_a_pass_that_keeps_up_stays_on_the_small_settings() -> None:
    # 60 rows, 40 decided: 20 left, fewer than decided and under one backlog batch.
    assert store.settle_backlog_regime(60, 40) == ("small", "keeping_up")
    assert store.new_recheck_cadence() == store.RECHECK_NEW_SECONDS
    # Left more than decided but no more than one backlog batch: still small.
    assert store.settle_backlog_regime(store.RECHECK_NEW_DRAINED_ROWS, 0) == ("small", "keeping_up")


def test_the_backlog_settings_stay_until_the_backlog_is_drained() -> None:
    store.settle_backlog_regime(600, 50)
    # The backlog settings now decide more than what is left: still the backlog settings (no flapping).
    assert store.settle_backlog_regime(400, 300) == ("backlog", "draining")
    assert store.settle_backlog_regime(120, 90) == ("backlog", "draining")
    # Drained: at most one backlog batch left.
    assert store.settle_backlog_regime(40, 20) == ("small", "drained")
    assert not store.new_backlog_high()
    assert store.new_recheck_cadence() == store.RECHECK_NEW_SECONDS
    assert store.new_recheck_budget(pass_budget.PASS_BUDGET_SECONDS) == pass_budget.PASS_BUDGET_SECONDS


def test_a_count_at_its_cap_is_never_read_drained() -> None:
    capped = store.RECHECK_NEW_BACKLOG_ROWS + 1
    assert store.settle_backlog_regime(capped, 0) == ("backlog", "over_threshold")
    # Decided more than the capped count: the real backlog is unknown, so the backlog settings stay.
    assert store.settle_backlog_regime(capped, capped) == ("backlog", "over_threshold")


async def test_a_count_over_the_threshold_takes_the_backlog_settings_in_the_same_pass(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _count(_db: Any, **_kw: Any) -> int:
        return store.RECHECK_NEW_BACKLOG_ROWS + 1

    batches: list[int] = []

    async def _recheck(_db: Any, *, batch: int, progress: Any, **_kw: Any) -> dict[str, int]:
        batches.append(batch)
        progress.selected += batch
        return {"to_validate": 1}

    class _Db:
        async def commit(self) -> None:
            return None

    monkeypatch.setattr(store, "count_new_backlog", _count)
    monkeypatch.setattr(store, "recheck_new", _recheck)
    progress = store.LookupRetryProgress()
    await store.drain_new(_Db(), batch=500, progress=progress)  # type: ignore[arg-type]
    assert batches == [store.RECHECK_NEW_BACKLOG_BATCH]
    assert progress.backlog == store.RECHECK_NEW_BACKLOG_ROWS + 1
    assert store.new_backlog_regime() == ("backlog", "over_threshold")


def test_the_pass_settings_say_which_settings_run_and_why() -> None:
    assert ctem_pass_runs.new_signal_recheck_settings()["regime"] == "small"
    store.settle_backlog_regime(600, 50)
    settings = ctem_pass_runs.new_signal_recheck_settings()
    assert settings["regime"] == "backlog"
    assert settings["regime_reason"] == "left_more_than_decided"
    assert settings["cadence_seconds"] == store.RECHECK_NEW_BACKLOG_SECONDS
    assert settings["budget_seconds"] == store.RECHECK_NEW_BACKLOG_BUDGET_SECONDS
    store.settle_backlog_regime(10, 30)
    drained = ctem_pass_runs.new_signal_recheck_settings()
    assert (drained["regime"], drained["regime_reason"]) == ("small", "drained")
    assert drained["cadence_seconds"] == store.RECHECK_NEW_SECONDS


def test_the_pass_log_states_the_settings_it_ran_and_the_next(caplog: pytest.LogCaptureFixture) -> None:
    progress = store.LookupRetryProgress(selected=50, committed={"watchlist": 45, "deferred": 5}, backlog=600)
    with caplog.at_level(logging.INFO, logger=passes.logger.name):
        passes._settle_new_signal_regime(progress)
    line = next(r.getMessage() for r in caplog.records if "new-signal recheck ran on" in r.getMessage())
    assert "ran on the small settings (no_backlog_counted)" in line
    assert "600 rows past the grace, 45 decided" in line
    assert "next pass: backlog (left_more_than_decided)" in line
    assert store.new_backlog_high()


def test_a_pass_that_counted_nothing_leaves_the_regime(caplog: pytest.LogCaptureFixture) -> None:
    store.settle_backlog_regime(600, 50)
    passes._settle_new_signal_regime(store.LookupRetryProgress())
    assert store.new_backlog_regime() == ("backlog", "left_more_than_decided")


def test_rows_left_new_or_failed_are_not_counted_decided() -> None:
    # #6237: a row whose read did not answer stays ``new`` and a row the gate could not decide is ``failed``:
    # both are still left, so 60 counted with 15 decided keeps the backlog settings (draining, not drained).
    store.settle_backlog_regime(600, 50)
    progress = store.LookupRetryProgress(selected=60, committed={"watchlist": 15, "new": 40, "failed": 5}, backlog=60)
    passes._settle_new_signal_regime(progress)
    assert store.new_backlog_regime() == ("backlog", "draining")
