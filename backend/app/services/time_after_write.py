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

"""Times an agent wrote that are later than the write itself (#6088).

A desk wrote case evidence "read between 16:53Z and 17:05Z" in a run that
ended at 17:01:46Z: the end of the window was invented, and the persona rule
against it (#2764, #5898) was not honoured. Nothing is refused here: the text
is kept and the times found later than the write (plus a small tolerance) are
named, so the writer can correct them and the reader never takes them as
observed.

Only explicit UTC times are read: an ISO 8601 date and time with ``Z`` or an
offset, or a bare ``HH:MM`` followed by ``Z`` or ``UTC`` (dated the day of the
write; one more than 12 hours ahead is read as the day before). A time right
after a future-facing word (expires, due, scheduled, next, deadline, valid)
is a plan, not an observation, and is left out.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta

#: Slack between the write and a time it names: the prompt clock is minute precision.
TOLERANCE = timedelta(seconds=60)

#: At most this many times are named in one flag.
_MAX_NAMED = 10

_ISO = re.compile(
    r"\b(\d{4})-(\d{2})-(\d{2})[T ](\d{2}):(\d{2})(?::(\d{2})(?:\.\d+)?)?\s?(Z|[+-]\d{2}:?\d{2})(?![\w:])"
)
_BARE = re.compile(r"(?<![\d:.T-])(\d{1,2}):(\d{2})(?::(\d{2}))?\s?(Z|UTC)\b")
_FUTURE_WORDS = re.compile(r"\b(expir\w*|due|schedul\w*|next|deadline|valid\w*|planned)\b[^.;\n]{0,24}$", re.I)


def _offset(text: str) -> timedelta:
    if text == "Z":
        return timedelta(0)
    sign = -1 if text[0] == "-" else 1
    digits = text[1:].replace(":", "")
    return sign * timedelta(hours=int(digits[:2]), minutes=int(digits[2:4]))


def _planned(text: str, start: int) -> bool:
    return bool(_FUTURE_WORDS.search(text[max(0, start - 40) : start]))


def times_after(text: str | None, at: datetime, *, tolerance: timedelta = TOLERANCE) -> list[str]:
    """The explicit UTC times in *text* later than *at* plus *tolerance*, as written, in order."""
    if not text:
        return []
    at = at if at.tzinfo else at.replace(tzinfo=UTC)
    at = at.astimezone(UTC)
    limit = at + tolerance
    found: list[tuple[int, str]] = []
    taken: list[tuple[int, int]] = []
    for match in _ISO.finditer(text):
        taken.append(match.span())
        if _planned(text, match.start()):
            continue
        year, month, day, hour, minute = (int(match.group(i)) for i in range(1, 6))
        second = int(match.group(6) or 0)
        try:
            local = datetime(year, month, day, hour, minute, second, tzinfo=UTC)
        except ValueError:
            continue
        when = local - _offset(match.group(7))
        if when > limit:
            found.append((match.start(), match.group(0)))
    for match in _BARE.finditer(text):
        if any(start <= match.start() < end for start, end in taken) or _planned(text, match.start()):
            continue
        hour, minute, second = int(match.group(1)), int(match.group(2)), int(match.group(3) or 0)
        if hour > 23 or minute > 59 or second > 59:
            continue
        when = at.replace(hour=hour, minute=minute, second=second, microsecond=0)
        if when - at > timedelta(hours=12):
            when -= timedelta(days=1)
        if when > limit:
            found.append((match.start(), match.group(0)))
    found.sort()
    named: list[str] = []
    for _, written in found:
        if written not in named:
            named.append(written)
    return named[:_MAX_NAMED]


def write_note(times: list[str], at: datetime) -> str:
    """The warning a write answers with when it named times later than itself."""
    if not times:
        return ""
    stamp = at.astimezone(UTC).strftime("%H:%M:%SZ")
    return (
        f"Times later than this write ({stamp}): {', '.join(times)}. They cannot have been observed: "
        "write the time a tool result gave, or say the end is not known."
    )


def delegated_result_note(text: str | None, completed_at: str | datetime | None) -> str:
    """One platform line for a delegated answer that names times later than its run's completion."""
    if not text or not completed_at:
        return ""
    if isinstance(completed_at, str):
        try:
            done = datetime.fromisoformat(completed_at.replace("Z", "+00:00"))
        except ValueError:
            return ""
    else:
        done = completed_at
    times = times_after(text, done)
    if not times:
        return ""
    stamp = (done if done.tzinfo else done.replace(tzinfo=UTC)).astimezone(UTC).strftime("%H:%M:%SZ")
    return (
        f"[platform] Times later than this run's completion ({stamp}): {', '.join(times)}, not observed. "
        "Do not relay them as evidence."
    )
