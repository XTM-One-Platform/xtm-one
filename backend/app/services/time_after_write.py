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
offset, or a bare ``HH:MM`` followed by ``Z`` or ``UTC``. A bare time takes the
date written beside it in the same clause (``17 Dec 2026``, ``17 Dec``,
``Dec 17``, ``2026-12-17``, today, yesterday, tomorrow), the write's year when
none is written (#6151); with no date it is dated the day of the write, and
one more than 12 hours ahead is read as the day before. A time right after a
future-facing word (expires, due, scheduled, next, deadline, valid, planned,
moved to, follow-up, reminder) is a plan, not an observation, and is
left out.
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
_FUTURE_WORDS = re.compile(
    r"\b(expir\w*|due|schedul\w*|next|deadline|valid\w*|planned|moved\s+to|follow-?ups?|reminders?)\b"
    r"[^.;\n]{0,24}$",
    re.I,
)

_MONTH = (
    r"(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?"
    r"|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)\.?"
)
_MONTHS = {
    name: index
    for index, name in enumerate(
        ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"), start=1
    )
}
#: A date written in words or digits beside a bare time (#6151).
_DATE = re.compile(
    r"\b(?:(?P<dmy_day>\d{1,2})\s+(?P<dmy_month>" + _MONTH + r")(?:,?\s+(?P<dmy_year>\d{4}))?"
    r"|(?P<mdy_month>" + _MONTH + r")\s+(?P<mdy_day>\d{1,2})(?:st|nd|rd|th)?(?:,?\s+(?P<mdy_year>\d{4}))?"
    r"|(?P<iso_year>\d{4})-(?P<iso_month>\d{2})-(?P<iso_day>\d{2})"
    r"|(?P<relative>today|yesterday|tomorrow))(?![\w:-])",
    re.I,
)
#: How far before a bare time its date is looked for, cut at the clause.
_DATE_BEFORE = 48
#: A clause ends at ``;``, a newline or a sentence end; the period of an abbreviated month
#: (``17 Dec. 16:39 UTC``, ``Sept. 3``) is part of the date, not a sentence end.
_CLAUSE_END = re.compile(
    r"[;\n]|(?<!\b(?:jan|feb|mar|apr|jun|jul|aug|sep|oct|nov|dec))(?<!\bsept)\.\s",
    re.I,
)
_DATE_AFTER = re.compile(r"\s*(?:on\s+|,\s*|\(\s*)?")


def _offset(text: str) -> timedelta:
    if text == "Z":
        return timedelta(0)
    sign = -1 if text[0] == "-" else 1
    digits = text[1:].replace(":", "")
    return sign * timedelta(hours=int(digits[:2]), minutes=int(digits[2:4]))


def _planned(text: str, start: int) -> bool:
    return bool(_FUTURE_WORDS.search(text[max(0, start - 40) : start]))


def _date_of(match: re.Match[str], at: datetime) -> datetime | None:
    """The midnight UTC of the date *match* names, the write's year when none is written."""
    relative = match.group("relative")
    if relative:
        shift = {"today": 0, "yesterday": -1, "tomorrow": 1}[relative.lower()]
        return at.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=shift)
    if match.group("iso_year"):
        year, month, day = int(match.group("iso_year")), int(match.group("iso_month")), int(match.group("iso_day"))
        written_year = True
    else:
        prefix = "dmy" if match.group("dmy_month") else "mdy"
        month = _MONTHS[match.group(f"{prefix}_month")[:3].lower()]
        day = int(match.group(f"{prefix}_day"))
        written_year = bool(match.group(f"{prefix}_year"))
        year = int(match.group(f"{prefix}_year")) if written_year else at.year
    try:
        date = datetime(year, month, day, tzinfo=UTC)
    except ValueError:
        return None
    if not written_year and abs(date - at) > timedelta(days=183):
        # "31 Dec" written on 1 Jan is last year's, "2 Jan" written on 30 Dec is next year's.
        try:
            date = date.replace(year=year - 1 if date > at else year + 1)
        except ValueError:
            return None
    return date


def _date_beside(text: str, start: int, end: int, at: datetime) -> datetime | None:
    """The date written in the same clause just before, else just after, the time at *start*..*end*."""
    window = text[max(0, start - _DATE_BEFORE) : start]
    ends = [found.end() for found in _CLAUSE_END.finditer(window)]
    if ends:
        window = window[ends[-1] :]
    before = list(_DATE.finditer(window))
    if before:
        return _date_of(before[-1], at)
    lead = _DATE_AFTER.match(text, end)
    after = _DATE.match(text, lead.end() if lead else end)
    return _date_of(after, at) if after else None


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
        date = _date_beside(text, match.start(), match.end(), at)
        if date is not None:
            when = date.replace(hour=hour, minute=minute, second=second)
        else:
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


#: A key naming a time still to come (``due_at``, ``next_check_at``, ``expires_at``, ``valid_until``):
#: its value is a plan, never an observation, so a shared-state value never flags it (#6160).
_PLANNED_KEY_PARTS = frozenset(
    {
        "due",
        "next",
        "expires",
        "expiry",
        "expire",
        "deadline",
        "valid",
        "until",
        "planned",
        "scheduled",
        "schedule",
        "follow",
        "reminder",
        "retry",
    }
)


def _planned_key(key: str) -> bool:
    parts = re.split(r"[^a-z0-9]+", key.lower())
    return any(part in _PLANNED_KEY_PARTS for part in parts)


def value_times_after(value: object, at: datetime, *, tolerance: timedelta = TOLERANCE) -> list[str]:
    """The explicit UTC times of a JSON value's text leaves later than *at* (#6160).

    A leaf under a key naming a planned time (``due_at``, ``next_check_at``) is left out:
    only times a writer says it observed (``last_at``, ``read_at``, ``as_of``) are judged.
    """
    named: list[str] = []

    def _walk(node: object) -> None:
        if len(named) >= _MAX_NAMED:
            return
        if isinstance(node, dict):
            for child_key, child in node.items():
                if not _planned_key(str(child_key)):
                    _walk(child)
        elif isinstance(node, list):
            for child in node:
                _walk(child)
        elif isinstance(node, str):
            for written in times_after(node, at, tolerance=tolerance):
                if written not in named:
                    named.append(written)

    _walk(value)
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
