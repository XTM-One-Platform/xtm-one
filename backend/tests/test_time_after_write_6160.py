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

"""A shared-state write naming a time later than itself is flagged, never refused (#6160).

The Posture Orchestrator wrote ``{"last_at": "2026-12-18T12:17:30Z"}`` into
``ctem:f4:state`` in a run whose last clock was 12:16:59Z and which completed
at 12:17:12Z. The write answer now names such a time, as a case write does (#6088).
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

from app.services.builtin_tools.shared_state import _times_after_write_line
from app.services.time_after_write import value_times_after

_AT = datetime(2026, 12, 18, 12, 17, 12, tzinfo=UTC)


def test_an_invented_last_at_is_named() -> None:
    value = {"refresh": {"remediation": {"last_at": "2026-12-18T12:17:30Z", "case": "ctem:case:1"}}}
    # 18 s ahead is inside the minute of tolerance; a minute and more is named.
    assert value_times_after(value, _AT) == []
    value["refresh"]["remediation"]["last_at"] = "2026-12-18T12:19:00Z"
    assert value_times_after(value, _AT) == ["2026-12-18T12:19:00Z"]


def test_observed_times_set_no_flag() -> None:
    value = {"last_at": "2026-12-18T12:16:59Z", "rows": [{"read_at": "2026-12-18T11:00:00Z"}]}
    assert value_times_after(value, _AT) == []


def test_a_planned_key_gets_no_warning() -> None:
    value = {
        "due_at": "2026-12-19T09:00:00Z",
        "next_check_at": "2026-12-20T09:00:00Z",
        "expires_at": "2026-12-25T00:00:00Z",
        "valid_until": "2026-12-25T00:00:00Z",
    }
    assert value_times_after(value, _AT) == []


def test_lists_and_non_text_leaves_are_walked() -> None:
    value = [{"at": "2026-12-18T13:00:00Z"}, 3, None, True, ["read at 13:30Z"]]
    assert value_times_after(value, _AT) == ["2026-12-18T13:00:00Z", "13:30Z"]


def test_the_write_answer_carries_the_line_only_when_a_time_is_ahead() -> None:
    assert _times_after_write_line({"last_at": "2000-01-01T00:00:00Z"}, None) == ""
    line = _times_after_write_line(None, {"runs": [{"at": "2999-01-01T00:00:00Z"}]})
    assert line.startswith("\nTimes read as later than this write") and "2999-01-01T00:00:00Z" in line


def test_set_shared_state_answers_through_the_check() -> None:
    source = (Path(__file__).resolve().parents[1] / "app" / "services" / "builtin_tools" / "shared_state.py").read_text(
        encoding="utf-8"
    )
    assert '_times_after_write_line(parsed_value, parsed["append_json"])' in source
