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

"""A bare HH:MM UTC time takes the date written beside it (#6151)."""

from __future__ import annotations

from datetime import UTC, datetime

from app.services.time_after_write import times_after

_MIDDAY = datetime(2026, 12, 18, 10, 46, 25, tzinfo=UTC)
_AFTER_MIDNIGHT = datetime(2026, 12, 18, 0, 29, tzinfo=UTC)


def test_a_time_on_an_earlier_written_date_is_not_flagged() -> None:
    assert times_after("telemetry only starts 17 Dec 2026 16:39 UTC", _MIDDAY) == []
    assert times_after("starts 17 Dec 2026 16:39 UTC", _MIDDAY) == []


def test_a_written_date_without_a_year_takes_the_write_year() -> None:
    assert times_after("read 17 Dec 09:31-09:33 UTC", _AFTER_MIDNIGHT) == []
    assert times_after("read 17 Dec 09:31 to 09:33 UTC", _AFTER_MIDNIGHT) == []
    assert times_after("read Dec 17 09:33 UTC", _AFTER_MIDNIGHT) == []
    assert times_after("read 2026-12-17 09:33 UTC", _AFTER_MIDNIGHT) == []
    assert times_after("read yesterday at 09:33 UTC", _AFTER_MIDNIGHT) == []


def test_a_date_written_after_the_time_is_read() -> None:
    assert times_after("read at 09:33 UTC on 17 Dec", _AFTER_MIDNIGHT) == []
    assert times_after("read at 09:33 UTC (17 Dec 2026)", _AFTER_MIDNIGHT) == []


def test_a_moved_plan_is_not_an_observation() -> None:
    assert times_after("check moved to 18 Dec 2026 at 09:00 UTC", _AFTER_MIDNIGHT) == []
    assert times_after("follow-up 22 Dec, 11:15 UTC", _AFTER_MIDNIGHT) == []


def test_the_same_day_window_end_is_still_flagged() -> None:
    at = datetime(2026, 12, 17, 17, 1, 46, tzinfo=UTC)
    assert times_after("read between 16:53Z and 17:05Z", at) == ["17:05Z"]


def test_an_observation_on_an_explicit_future_date_is_still_flagged() -> None:
    at = datetime(2026, 12, 18, 10, 0, tzinfo=UTC)
    assert times_after("observed 19 Dec 2026 08:00 UTC", at) == ["08:00 UTC"]
    assert times_after("observed tomorrow 08:00 UTC", at) == ["08:00 UTC"]


def test_a_date_in_another_clause_is_not_borrowed() -> None:
    at = datetime(2026, 12, 18, 10, 0, tzinfo=UTC)
    assert times_after("opened 17 Dec 2026; read at 11:30 UTC", at) == ["11:30 UTC"]


def test_a_date_without_a_year_across_new_year() -> None:
    new_year = datetime(2027, 1, 1, 0, 30, tzinfo=UTC)
    assert times_after("read 31 Dec 23:50 UTC", new_year) == []
    end_of_year = datetime(2026, 12, 30, 23, 0, tzinfo=UTC)
    assert times_after("observed 2 Jan 08:00 UTC", end_of_year) == ["08:00 UTC"]


def test_an_abbreviated_month_with_a_period_keeps_its_date() -> None:
    assert times_after("telemetry only starts 17 Dec. 16:39 UTC", _MIDDAY) == []
    assert times_after("read Dec. 17 09:33 UTC", _AFTER_MIDNIGHT) == []
    assert times_after("read 17 Sept. 09:33 UTC", datetime(2026, 9, 18, 0, 29, tzinfo=UTC)) == []


def test_a_sentence_end_still_cuts_the_date_window() -> None:
    at = datetime(2026, 12, 18, 10, 0, tzinfo=UTC)
    assert times_after("opened 17 Dec 2026. Read at 11:30 UTC", at) == ["11:30 UTC"]
