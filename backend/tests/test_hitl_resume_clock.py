# Copyright (c) 2025-2026 Filigran SAS
#
# This file is part of the XTM One Enterprise Edition ("EE") and is
# licensed under the XTM One Enterprise Edition License (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://github.com/XTM-One-Platform/xtm-one/blob/main/LICENSE
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.

"""A HITL resume keeps the run's clocks honest (issue #1645)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from app.services import hitl_resume_clock as clock
from app.services.builtin_tools.prompting import (TIME_QUOTING_RULE,
                                                  format_datetime_prompt)
from app.services.schedule_overlap import wall_time_refusal

T0 = datetime(2026, 11, 24, 4, 0, tzinfo=UTC)


def _run(**context: Any) -> SimpleNamespace:
    return SimpleNamespace(trigger_context=dict(context), started_at=T0)


def test_a_pause_is_counted_apart_and_summed() -> None:
    run = _run(type="work_item")
    clock.mark_paused(run, now=T0)
    assert clock.close_pause(run, now=T0 + timedelta(minutes=10)) == 600
    clock.mark_paused(run, now=T0 + timedelta(minutes=20))
    clock.close_pause(run, now=T0 + timedelta(minutes=21))
    assert clock.awaiting_human_seconds(run) == 660
    assert clock.AWAITING_HUMAN_SINCE_KEY not in run.trigger_context
    assert run.trigger_context["type"] == "work_item"


def test_a_run_paused_before_the_fix_adds_nothing() -> None:
    run = _run()
    assert clock.close_pause(run, now=T0) is None
    assert clock.awaiting_human_seconds(run) is None


def test_an_unreadable_start_of_pause_never_raises() -> None:
    run = _run(**{clock.AWAITING_HUMAN_SINCE_KEY: "not a time"})
    assert clock.close_pause(run, now=T0) is None
    assert clock.AWAITING_HUMAN_SINCE_KEY not in run.trigger_context


def test_the_wall_time_leaves_the_pause_out() -> None:
    run = _run(**{clock.AWAITING_HUMAN_SECONDS_KEY: 3000})
    now = T0 + timedelta(seconds=3300)
    assert wall_time_refusal(run, effective_timeout=600, now=now) is None
    assert wall_time_refusal(_run(), effective_timeout=600, now=now) is not None


class _FrozenClock(datetime):
    """``datetime`` whose ``now`` is the instant a test sets: the prompt clock
    reads ``datetime.now(UTC)`` at call time, so a test that let the real clock
    run failed whenever "now" printed like the stale stamp (the 01:00 UTC minute)."""

    instant = T0

    @classmethod
    def now(cls, tz=None):  # type: ignore[override]
        return cls.instant if tz is None else cls.instant.astimezone(tz)


@pytest.fixture
def frozen_now(monkeypatch):
    """Sets the instant ``format_datetime_prompt`` reads as now."""
    import datetime as datetime_module

    monkeypatch.setattr(datetime_module, "datetime", _FrozenClock)

    def _set(instant: datetime) -> None:
        _FrozenClock.instant = instant

    _set(T0)
    return _set


def test_the_prompt_clock_is_restamped_with_its_local_line(frozen_now) -> None:
    stale = (
        "persona\n\nCurrent date and time (UTC): Monday, November 23, 2026 at 01:00 UTC\n"
        "User's local time (Europe/Paris): Monday, November 23, 2026 at 02:00\n\nRun context"
    )
    fresh = clock.restamp_prompt_clock(stale)
    assert "November 23, 2026 at 01:00" not in fresh
    assert "November 23, 2026 at 02:00" not in fresh
    # T0 is Tuesday 24 November 2026, 04:00 UTC, 05:00 in Paris.
    assert fresh == (
        "persona\n\nCurrent date and time (UTC): Tuesday, November 24, 2026 at 04:00 UTC\n"
        "User's local time (Europe/Paris): Tuesday, November 24, 2026 at 05:00\n"
        f"{TIME_QUOTING_RULE}\n\nRun context"
    )


def test_a_prompt_without_clock_is_unchanged() -> None:
    assert clock.restamp_prompt_clock("no clock here") == "no clock here"


@pytest.mark.parametrize(
    "now",
    [
        T0,
        # The stale stamp's own minute on another day: the case that failed in
        # the merge queue when the suite ran at 01:00 UTC.
        datetime(2026, 12, 2, 1, 0, 16, tzinfo=UTC),
    ],
    ids=["another-time", "same-minute-another-day"],
)
def test_a_utc_only_clock_is_restamped(frozen_now, now) -> None:
    frozen_now(now)
    stale = "x\nCurrent date and time (UTC): Monday, November 23, 2026 at 01:00 UTC\ny"
    fresh = clock.restamp_prompt_clock(stale)
    assert "Monday, November 23, 2026" not in fresh
    assert fresh == (
        f"x\nCurrent date and time (UTC): {now.strftime('%A, %B %d, %Y at %H:%M UTC')}\n{TIME_QUOTING_RULE}\ny"
    )


def test_the_time_quoting_rule_is_restamped_once(frozen_now) -> None:
    # Issue #2764: the rule line under the clock is replaced with it, never doubled.
    frozen_now(T0 - timedelta(days=400))
    stale = f"x{format_datetime_prompt('Europe/Paris')}\ny"
    frozen_now(T0)
    fresh = clock.restamp_prompt_clock(stale)
    assert fresh != stale
    assert fresh.count(TIME_QUOTING_RULE) == 1
    assert fresh.startswith("x\nCurrent date and time (UTC): ") and fresh.endswith(f"\n{TIME_QUOTING_RULE}\ny")
