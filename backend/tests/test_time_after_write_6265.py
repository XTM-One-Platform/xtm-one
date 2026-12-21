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

"""A planned future time is not flagged as later than its write (#6265)."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from app.services.time_after_write import times_after

_19_DEC = datetime(2026, 12, 19, 9, 4, 41, tzinfo=UTC)
_19_DEC_ITS = datetime(2026, 12, 19, 9, 3, 59, tzinfo=UTC)
_18_DEC = datetime(2026, 12, 18, 9, 55, 51, tzinfo=UTC)
_19_DEC_EARLY = datetime(2026, 12, 19, 8, 30, tzinfo=UTC)
_17_DEC = datetime(2026, 12, 17, 17, 1, 46, tzinfo=UTC)


@pytest.mark.parametrize(
    ("text", "at", "expected"),
    [
        ("Still waiting on the Platform Team ticket; next check on 21 Dec 2026 at 08:31 UTC.", _19_DEC, []),
        ("Has not changed since 14 Dec 2026, 08:31 UTC.", _19_DEC, []),
        ("ITS-503 is not stale until 22 Dec 2026 at 13:16 UTC.", _19_DEC_ITS, []),
        ("Next check on Mon 21 Dec 2026, 11:19 UTC.", _18_DEC, []),
        ("Reminder armed for 21 Dec 2026 at 11:19 UTC.", _19_DEC, []),
        ("The follow-up window ends 21 Dec 2026 at 11:19 UTC.", _19_DEC, []),
        ("The reminder re-reads ITS-503 on 19 Dec 2026 at 09:00 UTC.", _19_DEC_EARLY, []),
        ("Checked again on 19 Dec 2026 at 09:00 UTC.", _19_DEC_EARLY, []),
        ("If still unchanged on 21 Dec 2026 at 11:19 UTC, escalate.", _19_DEC, []),
        ("21 Dec 2026 at 11:19 UTC is a planned check.", _19_DEC, []),
        ("Next check 21 Dec at 11:19 UTC.", _19_DEC, []),
        ("Read between 16:53Z and 17:05Z.", _17_DEC, ["17:05Z"]),
    ],
)
def test_every_row_of_the_issue_table(text: str, at: datetime, expected: list[str]) -> None:
    assert times_after(text, at) == expected


def test_a_plan_word_after_the_time_is_read_in_its_clause_only() -> None:
    assert times_after("read at 17:05Z. A planned check follows", _17_DEC) == ["17:05Z"]


def test_the_end_of_an_observed_window_is_still_judged() -> None:
    assert times_after("queries ran from 16:53Z until 17:05Z", _17_DEC) == ["17:05Z"]
    assert times_after("read until 17:05Z", _17_DEC) == ["17:05Z"]


def test_a_later_day_is_a_plan_unless_observed() -> None:
    assert times_after("escalation on 20 Dec 2026 at 08:00 UTC", _19_DEC) == []
    assert times_after("observed 20 Dec 2026 08:00 UTC", _19_DEC) == ["08:00 UTC"]
    assert times_after("at 2026-12-20T08:00:00Z", _19_DEC) == ["2026-12-20T08:00:00Z"]
