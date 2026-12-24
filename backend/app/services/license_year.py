# SPDX-License-Identifier: Apache-2.0

"""The contract year the yearly license ceiling is counted in.

The yearly ceiling is sold per contract year, so it starts again on the license
anniversary (``agent_failure_pool.resolve_year_window``, shared with the agent
failure pool), not on 1 January. A license always carries the dates of its
contract: one reissued mid-contract (packs added) has the same start date, so it
stays in the same year, and a renewal has a new one, so it opens a new year.

Charges keep going to the calendar-year counters
(``quota:usage:_global:<type>:_total:2026``): a contract year is the counters of
the calendar years it spans, less a mark, what the counter held when the
contract year began (:func:`year_starts`). Nothing changes in how a charge, a
refund, a flush or a read-back works, and pods of the version before this one
keep adding to the same counters during a rolling deploy.

The mark is written once, by the first read of a contract year. At the
anniversary it is what the counter holds. When the year is already under way
(the upgrade to this version, a license installed late), the usage since its
start is added up from the daily and monthly rows of ``quota_global_usage``.
Whatever those rows do not cover is counted before the start, so usage of the
previous contract year never blocks this one.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from redis.asyncio import Redis
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.quota import QuotaGlobalUsage, QuotaLicenseYear

if TYPE_CHECKING:
    from app.services.agent_failure_pool import PoolWindow

#: The counters a license ceiling adds up.
LICENSE_USAGE_TYPES = ("agentic", "sandbox")


@dataclass(frozen=True)
class LicenseYear:
    """A contract year and what the calendar-year counters held at its start."""

    window: PoolWindow
    #: Per usage type: the count of the counter of ``window.start``'s calendar
    #: year that belongs to the contract year before.
    starts: Mapping[str, int]

    def calendar_keys(self, now: datetime) -> list[str]:
        """The calendar-year period keys this contract year spans up to *now*."""
        return [str(year) for year in range(self.window.start.astimezone(UTC).year, now.year + 1)]


# One opening at a time per process: each takes a second connection, and every
# quota check of the process finds the marks missing at once at an anniversary.
_opening = asyncio.Lock()


async def year_starts(db: AsyncSession, redis: Redis, window: PoolWindow, now: datetime) -> dict[str, int]:
    """The marks of the contract year *window*, written by its first read."""
    marks = await _read_marks(db, window)
    if len(marks) == len(LICENSE_USAGE_TYPES):
        return marks
    async with _opening:
        marks = await _read_marks(db, window)
        if len(marks) == len(LICENSE_USAGE_TYPES):
            return marks
        await _open_year(db, redis, window, now)
    return await _read_marks(db, window)


async def _read_marks(db: AsyncSession, window: PoolWindow) -> dict[str, int]:
    rows = await db.execute(
        select(QuotaLicenseYear.usage_type, QuotaLicenseYear.count_at_start).where(
            QuotaLicenseYear.start_at == window.start
        )
    )
    return {row.usage_type: row.count_at_start for row in rows.all()}


async def _open_year(db: AsyncSession, redis: Redis, window: PoolWindow, now: datetime) -> None:
    """Write the marks of *window*; the first writer wins.

    Committed on a session of its own: the caller's transaction may be long, or
    roll back.
    """
    from app.api.v1.platform_settings_helpers import get_platform_settings
    from app.core.database import async_session
    from app.services.quota import _get_global_count

    start = window.start.astimezone(UTC)
    year = str(start.year)
    created_at = (await get_platform_settings(db)).created_at
    # Nothing the counter holds can be older than the platform or than the
    # calendar year itself.
    oldest = max(created_at or datetime.min.replace(tzinfo=UTC), datetime(start.year, 1, 1, tzinfo=UTC))
    marks = dict.fromkeys(LICENSE_USAGE_TYPES, 0)
    if start > oldest:
        for usage_type in LICENSE_USAGE_TYPES:
            rows = await db.execute(
                select(QuotaGlobalUsage.period, QuotaGlobalUsage.count).where(
                    QuotaGlobalUsage.usage_type == usage_type,
                    QuotaGlobalUsage.period.like(f"{year}-%"),
                )
            )
            saved = {period: count for period, count in rows.tuples()}
            if now.year == start.year:
                # Redis runs ahead of the rows by up to one flush.
                for key in (now.strftime("%Y-%m-%d"), now.strftime("%Y-%m")):
                    saved[key] = await _get_global_count(redis, usage_type, key)
            held = await _get_global_count(redis, usage_type, year)
            marks[usage_type] = max(held - usage_since(saved, start), 0)
    async with async_session() as own_db:
        await own_db.execute(
            pg_insert(QuotaLicenseYear)
            .values(
                [
                    {"usage_type": usage_type, "start_at": window.start, "count_at_start": count}
                    for usage_type, count in marks.items()
                ]
            )
            .on_conflict_do_nothing()
        )
        await own_db.commit()


def usage_since(saved: Mapping[str, int], start: datetime) -> int:
    """The usage the daily and monthly counts *saved* prove since *start*.

    Whole days and whole months only: a day or a month *start* cuts in two may
    hold usage from before it. A month counts for the larger of its own count
    and the sum of its days, since either may have been recorded for only part
    of it.
    """
    midnight = start.replace(hour=0, minute=0, second=0, microsecond=0)
    first_day = start.strftime("%Y-%m-%d")
    first_month = start.strftime("%Y-%m")
    whole_day = start == midnight
    whole_month = whole_day and start.day == 1
    days: dict[str, int] = {}
    months: dict[str, int] = {}
    for period, count in saved.items():
        if len(period) == 10 and (period > first_day or (whole_day and period == first_day)):
            days[period[:7]] = days.get(period[:7], 0) + count
        elif len(period) == 7 and (period > first_month or (whole_month and period == first_month)):
            months[period] = count
    return sum(max(days.get(month, 0), months.get(month, 0)) for month in days.keys() | months.keys())


async def restart_year(db: AsyncSession, year: LicenseYear, counts: Mapping[str, int]) -> None:
    """Move the marks of *year* to *counts*, in *db*'s transaction: its usage
    reads 0 once that commits (a support-code reset)."""
    for usage_type, count in counts.items():
        stmt = pg_insert(QuotaLicenseYear).values(
            usage_type=usage_type, start_at=year.window.start, count_at_start=count
        )
        await db.execute(
            stmt.on_conflict_do_update(
                index_elements=[QuotaLicenseYear.usage_type, QuotaLicenseYear.start_at],
                set_={"count_at_start": stmt.excluded.count_at_start},
            )
        )


__all__ = [
    "LICENSE_USAGE_TYPES",
    "LicenseYear",
    "restart_year",
    "usage_since",
    "year_starts",
]
