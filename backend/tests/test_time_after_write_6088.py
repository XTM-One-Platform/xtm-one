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

"""Times later than their own write are named, never refused (#6088)."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

from app.services.time_after_write import delegated_result_note, times_after, write_note

_AT = datetime(2026, 12, 17, 17, 1, 46, tzinfo=UTC)


def test_the_end_of_a_window_after_the_write_is_named() -> None:
    assert times_after("EDR evidence read between 16:53Z and 17:05Z", _AT) == ["17:05Z"]
    assert times_after("queries ran from 16:53Z until 17:05Z", _AT) == ["17:05Z"]


def test_earlier_times_set_no_flag() -> None:
    assert times_after("read at 16:53Z, then 17:01 UTC, then 2026-12-17T16:59:00Z", _AT) == []


def test_the_minute_of_the_write_is_within_the_tolerance() -> None:
    assert times_after("read until about 17:02Z", _AT) == []
    assert times_after("read at 17:02Z", _AT) == []


def test_a_time_on_another_explicit_date_is_compared_with_that_date() -> None:
    assert times_after("read at 2026-12-16T23:59:00Z", _AT) == []
    assert times_after("read at 2026-12-18T09:00:00Z", _AT) == ["2026-12-18T09:00:00Z"]


def test_an_offset_is_read() -> None:
    assert times_after("read at 2026-12-17T18:05:00+01:00", _AT) == ["2026-12-17T18:05:00+01:00"]
    assert times_after("read at 2026-12-17T17:55:00+01:00", _AT) == []


def test_a_bare_time_far_ahead_is_read_as_the_day_before() -> None:
    late = datetime(2026, 12, 17, 0, 30, tzinfo=UTC)
    assert times_after("read at 23:50Z", late) == []


def test_a_time_range_is_not_an_offset() -> None:
    """#6496: "13:21-13:23" was read as 13:21 at UTC-13:23, a day later."""
    at = datetime(2026, 12, 21, 14, 0, tzinfo=UTC)
    assert times_after("read 2026-12-21 13:21-13:23", at) == []
    assert times_after("read 2026-12-21 13:21-13:23 UTC", at) == []
    assert times_after("read 2026-12-21 09:00-09:30", at) == []
    for offset in ("2026-12-21T13:21-05:00", "2026-12-21 13:21:00-05:00", "2026-12-21 13:21 -0500"):
        assert times_after(f"read {offset}", at) == [offset]


def test_the_notes_state_the_fact_and_leave_the_judgment() -> None:
    """#6496: true for a plan, an observation and a past time whose date is too far to be read."""
    note = write_note(["17:05Z"], _AT)
    line = delegated_result_note("reads were made between 16:53Z and 17:05Z", _AT.isoformat())
    assert line.startswith("[platform]")
    for text in (note, line):
        assert "(17:01:46Z): 17:05Z." in text
        assert "A planned time is fine." in text and "no date next to it is read as the same day's" in text
        assert "not observed" not in text and "cannot" not in text
    assert write_note([], _AT) == ""


def test_a_delegated_answer_with_earlier_times_is_unchanged() -> None:
    assert delegated_result_note("read between 16:53Z and 17:00Z", _AT.isoformat()) == ""
    assert delegated_result_note("read at 17:05Z", None) == ""


def test_the_case_writer_and_the_task_readers_call_the_check() -> None:
    root = Path(__file__).resolve().parents[1] / "app" / "services" / "builtin_tools"
    cases = (root / "ctem_cases.py").read_text(encoding="utf-8")
    readers = (root / "handover.py").read_text(encoding="utf-8")
    assert "times_after(" in cases and '"time_after_write"' in cases
    assert readers.count("delegated_result_note(") == 2
