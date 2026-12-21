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

"""Same-day deadlines, quoted times and the planned times of the written object are plans (#6390)."""

from __future__ import annotations

import inspect
from datetime import UTC, datetime
from types import SimpleNamespace

from app.services.builtin_tools import ctem_cases
from app.services.time_after_write import planned_times_of, times_after, value_times_after

_NOTE_AT = datetime(2026, 12, 21, 9, 12, 44, tzinfo=UTC)
_STATE_AT = datetime(2026, 12, 21, 9, 15, 23, tzinfo=UTC)
_TIMER_NOTE_AT = datetime(2026, 12, 21, 8, 19, 11, tzinfo=UTC)
_SLA = datetime(2026, 12, 21, 12, 19, 54, tzinfo=UTC)
_TIMER_DUE = datetime(2026, 12, 21, 8, 30, tzinfo=UTC)


def test_a_same_day_sla_with_its_date_is_a_plan() -> None:
    assert times_after("the indicative SLA (21 Dec 12:19 UTC)", _NOTE_AT) == []


def test_deadline_nouns_are_plan_words() -> None:
    assert times_after("target 12:19 UTC", _STATE_AT) == []
    assert times_after("SLA 12:19 UTC", _STATE_AT) == []
    assert times_after("review date 21 Dec 12:19 UTC", _STATE_AT) == []


def test_by_right_before_the_time_is_a_plan() -> None:
    assert times_after("close it by 12:19 UTC", _STATE_AT) == []
    assert times_after("close it by 21 Dec at 12:19 UTC", _STATE_AT) == []


def test_by_away_from_the_time_is_still_judged() -> None:
    assert times_after("sent by the office at 12:19 UTC", _STATE_AT) == ["12:19 UTC"]


def test_an_observation_after_a_deadline_noun_is_still_judged() -> None:
    assert times_after("target host read at 12:19 UTC", _STATE_AT) == ["12:19 UTC"]


def test_a_quoted_time_is_not_an_observation() -> None:
    assert times_after("for example 'SLA 21 Dec 12:19 UTC', 'target', 'by'", _STATE_AT) == []
    assert times_after('The office said "SLA 21 Dec 12:19 UTC" is flagged.', _STATE_AT) == []
    assert times_after('"read at 12:19 UTC"', _STATE_AT) == []
    assert times_after("\u201cread at 12:19 UTC\u201d", _STATE_AT) == []
    assert times_after("\u2018read at 12:19 UTC\u2019", _STATE_AT) == []


def test_an_apostrophe_opens_no_quote() -> None:
    assert times_after("the desk's read at 12:19 UTC, Sam's note", _STATE_AT) == ["12:19 UTC"]


def test_a_quote_ends_at_its_line() -> None:
    assert times_after('he wrote "plan\nread at 12:19 UTC"', _STATE_AT) == ["12:19 UTC"]


def test_a_time_equal_to_a_timer_the_run_armed_is_a_plan() -> None:
    text = "The loop collects the read at 08:30 UTC."
    assert times_after(text, _TIMER_NOTE_AT, planned=[_TIMER_DUE]) == []


def test_without_the_matching_timer_the_time_is_still_judged() -> None:
    assert times_after("The loop collected the read at 08:30 UTC.", _TIMER_NOTE_AT) == ["08:30 UTC"]
    other = datetime(2026, 12, 22, 8, 30, tzinfo=UTC)
    assert times_after("The loop collected the read at 08:30 UTC.", _TIMER_NOTE_AT, planned=[other]) == ["08:30 UTC"]


def test_a_time_equal_to_a_planned_field_of_the_case_is_a_plan() -> None:
    case = SimpleNamespace(sla_due_at=_SLA, due_at=None, accepted_until=None)
    planned = planned_times_of(case)
    assert planned == [_SLA]
    assert times_after("the case closes at 12:19 UTC", _NOTE_AT, planned=planned) == []
    assert times_after("the case closes at 2026-12-21T12:19:00Z", _NOTE_AT, planned=planned) == []
    assert times_after("read at 12:20 UTC", _NOTE_AT, planned=planned) == ["12:20 UTC"]


def test_still_flagged_cases_of_the_issue() -> None:
    assert times_after("read at 12:19 UTC", _STATE_AT) == ["12:19 UTC"]
    assert times_after("ran from 16:53Z until 17:05Z", datetime(2026, 12, 17, 17, 1, 46, tzinfo=UTC)) == ["17:05Z"]


def test_the_shared_state_path_takes_the_same_rules() -> None:
    value = {"ruling": "without a plan word (for example 'SLA 21 Dec 12:19 UTC', 'target', 'by')"}
    assert value_times_after(value, _STATE_AT) == []
    assert value_times_after({"note": "read at 12:19 UTC"}, _STATE_AT) == ["12:19 UTC"]
    assert value_times_after({"note": "collects at 08:30 UTC"}, _TIMER_NOTE_AT, planned=[_TIMER_DUE]) == []


def test_the_case_writer_passes_the_planned_times() -> None:
    source = inspect.getsource(ctem_cases.build_ctem_case_tools)
    assert "planned=planned" in source and "planned_times_of(case)" in source
    assert "run_timer_due_times(" in source
