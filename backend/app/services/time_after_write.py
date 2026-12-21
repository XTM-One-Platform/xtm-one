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
moved to, follow-up, reminder, until, re-check, check again, re-read, ends) is
a plan, not an observation, and is left out; a date written between the word
and the time does not count in the distance (``next check on Mon 21 Dec 2026
at 08:31 UTC``), and "planned" or "scheduled" right after the time counts too
(#6265). "until" after a time or an observation verb is the end of a window
(``ran from 16:53Z until 17:05Z``) and is still judged. A bare time dated on a
later calendar day than the write is a plan unless an observation verb
(observed, read, ran, ...) precedes it in its clause (#6265); an ISO timestamp
is a machine value (a shared-state ``at``) and is always judged.

A deadline noun (SLA, target, review date) before the time is a plan too,
unless an observation verb stands between them (``target host read at 12:19
UTC`` is judged); "by" counts only right before the time (``by 12:19 UTC``),
so ``sent by X at 12:19 UTC`` is judged. A time inside a quoted span of its
line ('...', "...", curly quotes) is a quotation, not the writer's observation,
and is left out. A write tied to an object passes that object's planned times
(``planned_times_of``: ``sla_due_at``, ``due_at``, ``accepted_until``,
``next_check_at``) and the due times of the timers its run armed: a written
time equal to one of them, to the minute and on the same date, is a plan (#6390).
"""

from __future__ import annotations

import re
from collections.abc import Iterable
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
    r"\b(expir\w*|due|schedul\w*|next|deadline|valid\w*|planned|moved\s+to|follow-?ups?|reminders?"
    r"|until|re-?checks?|check(?:ed|s)?\s+again|re-?read\w*|ends?|slas?|targets?|review\s+date)\b",
    re.I,
)
#: Deadline nouns among the plan words: an observation verb between one and the time cancels it (#6390).
_DEADLINE_NOUNS = frozenset({"sla", "slas", "target", "targets", "review date"})
#: "by" right before the time, a date and "at" aside ("by 12:19 UTC", "by 21 Dec at 12:19 UTC").
_BY_RIGHT_BEFORE = re.compile(r"\bby\s*(?:at\s*)?$", re.I)
#: A quoted span on one line: double, curly, or single quotes not inside a word (an apostrophe is not one).
_QUOTED = re.compile(r"\"[^\"\n]*\"|\u201c[^\u201d\n]*\u201d|\u2018[^\u2019\n]*\u2019|(?<!\w)'[^'\n]*'(?!\w)")
#: Fields of an object naming a time still to come (#6390): a written time equal to one is a plan.
PLANNED_FIELDS: tuple[str, ...] = ("sla_due_at", "due_at", "accepted_until", "next_check_at")
#: How far the plan word may end before the time, the dates between them left out.
_PLAN_GAP = 24
#: A plan word written right after the time, in the same clause ("11:19 UTC is a planned check").
_PLAN_AFTER = re.compile(r"[^.;\n]{0,24}?\b(?:planned|scheduled)\b", re.I)
#: A weekday written before a date ("Mon 21 Dec 2026").
_WEEKDAY = re.compile(
    r"\b(?:monday|tuesday|wednesday|thursday|friday|saturday|sunday|mon|tues?|wed|thu(?:rs?)?|fri|sat|sun)\b\.?,?",
    re.I,
)
#: A verb saying the writer saw the time happen: the time is judged even on a later date.
_OBSERVED = re.compile(
    r"(?<!-)\b(?:observed|read|ran|seen|saw|queried|polled|collected|measured|happened|occurred|detected"
    r"|logged|recorded|received|sent)\b",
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


def _clause_before(text: str, start: int, reach: int) -> str:
    """The text of the time's clause before *start*, at most *reach* characters."""
    window = text[max(0, start - reach) : start]
    ends = [found.end() for found in _CLAUSE_END.finditer(window)]
    return window[ends[-1] :] if ends else window


def _planned(text: str, start: int, end: int) -> bool:
    """Whether the time at *start*..*end* is a plan: a plan word just before it, dates aside, or just after."""
    window = _clause_before(text, start, 80)
    # "next check on Mon 21 Dec 2026 at 08:31 UTC": the written date is not distance (#6265).
    window = _WEEKDAY.sub("", _DATE.sub("", window))
    if _BY_RIGHT_BEFORE.search(window):
        return True
    for word in _FUTURE_WORDS.finditer(window):
        if len(window) - word.end() > _PLAN_GAP:
            continue
        if re.sub(r"\s+", " ", word.group(1).lower()) in _DEADLINE_NOUNS and _OBSERVED.search(window[word.end() :]):
            # "target host read at 12:19 UTC": the noun names a thing, the time an observation.
            continue
        if word.group(1).lower() == "until":
            lead = window[: word.start()]
            # "ran from 16:53Z until 17:05Z" is the end of an observed window (#6088).
            if _BARE.search(lead) or _ISO.search(lead) or _OBSERVED.search(lead):
                continue
        return True
    return bool(_PLAN_AFTER.match(text, end))


def _later_day_plan(text: str, start: int, day: datetime, at: datetime) -> bool:
    """A bare time dated on a later calendar day than the write, no observation verb before it (#6265)."""
    if day.date() <= at.date():
        return False
    return not _OBSERVED.search(_clause_before(text, start, _DATE_BEFORE + 32))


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


def _utc(value: datetime) -> datetime:
    return (value if value.tzinfo else value.replace(tzinfo=UTC)).astimezone(UTC)


def _minute(value: datetime) -> datetime:
    return _utc(value).replace(second=0, microsecond=0)


def planned_times_of(obj: object) -> list[datetime]:
    """The planned times an object carries (:data:`PLANNED_FIELDS`), the unset ones left out (#6390)."""
    times: list[datetime] = []
    for name in PLANNED_FIELDS:
        value = getattr(obj, name, None)
        if isinstance(value, datetime):
            times.append(value)
    return times


def times_after(
    text: str | None,
    at: datetime,
    *,
    tolerance: timedelta = TOLERANCE,
    planned: Iterable[datetime] = (),
) -> list[str]:
    """The explicit UTC times in *text* later than *at* plus *tolerance*, as written, in order.

    A time equal to one of *planned* (the object's planned fields, a timer the run armed), to the
    minute, is a plan and is left out (#6390).
    """
    if not text:
        return []
    at = _utc(at)
    limit = at + tolerance
    plans = {_minute(when) for when in planned if isinstance(when, datetime)}
    quoted = [match.span() for match in _QUOTED.finditer(text)]
    found: list[tuple[int, str]] = []
    taken: list[tuple[int, int]] = []
    for match in _ISO.finditer(text):
        taken.append(match.span())
        if any(start <= match.start() < end for start, end in quoted) or _planned(text, match.start(), match.end()):
            continue
        year, month, day, hour, minute = (int(match.group(i)) for i in range(1, 6))
        second = int(match.group(6) or 0)
        try:
            local = datetime(year, month, day, hour, minute, second, tzinfo=UTC)
        except ValueError:
            continue
        when = local - _offset(match.group(7))
        if when > limit and _minute(when) not in plans:
            found.append((match.start(), match.group(0)))
    for match in _BARE.finditer(text):
        if any(start <= match.start() < end for start, end in taken + quoted) or _planned(
            text, match.start(), match.end()
        ):
            continue
        hour, minute, second = int(match.group(1)), int(match.group(2)), int(match.group(3) or 0)
        if hour > 23 or minute > 59 or second > 59:
            continue
        date = _date_beside(text, match.start(), match.end(), at)
        if date is not None:
            when = date.replace(hour=hour, minute=minute, second=second)
            if _later_day_plan(text, match.start(), when, at):
                continue
        else:
            when = at.replace(hour=hour, minute=minute, second=second, microsecond=0)
            if when - at > timedelta(hours=12):
                when -= timedelta(days=1)
        if when > limit and _minute(when) not in plans:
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


def value_times_after(
    value: object,
    at: datetime,
    *,
    tolerance: timedelta = TOLERANCE,
    planned: Iterable[datetime] = (),
) -> list[str]:
    """The explicit UTC times of a JSON value's text leaves later than *at* (#6160).

    A leaf under a key naming a planned time (``due_at``, ``next_check_at``) is left out:
    only times a writer says it observed (``last_at``, ``read_at``, ``as_of``) are judged.
    """
    named: list[str] = []
    plans = list(planned)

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
            for written in times_after(node, at, tolerance=tolerance, planned=plans):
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
