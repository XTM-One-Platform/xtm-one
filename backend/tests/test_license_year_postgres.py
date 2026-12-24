"""The yearly license ceiling counted from the license anniversary (#6572),
against a real PostgreSQL.

Same scratch-database recipe as ``test_quota_global_postgres.py``, skipped
without ``DATABASE_URL``. Each test sets the clock and the license it needs, and
drives the real gate, charge, flush and reset.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

import app.enterprise.licensing as licensing
import app.models  # noqa: F401 - every model, for ALL_TABLES
from app.core import config
from app.models.platform_settings import PlatformSettings
from app.models.quota import QuotaGlobalUsage, QuotaLicenseYear
from app.services import quota
from app.services.license_year import usage_since
from app.services.quota import (
    QuotaExceededError,
    _global_usage_key,
    check_agentic_quota,
    flush_quota_usage,
    get_agentic_quota_periods,
    increment_agentic_usage,
    platform_agentic_usage,
    refund_agentic_usage,
    reset_platform_quota_usage,
)
from tests.scratch_database import ALL_TABLES, scratch_database
from tests.test_quota_global_durability import _Redis

pytestmark = pytest.mark.integration

# Captured at import, before the suite-wide fixtures swap them.
_REAL_LOAD_GLOBAL_BASELINE = quota._load_global_baseline
_REAL_LOAD_LICENSE_YEAR = quota._load_license_year

_PLATFORM_CREATED = datetime(2025, 3, 1, tzinfo=UTC)
_START = datetime(2026, 7, 1, tzinfo=UTC)


class _Platform:
    """One platform: its clock, its license and its yearly ceiling."""

    def __init__(self, monkeypatch, session, sessions, redis: _Redis) -> None:
        self._monkeypatch = monkeypatch
        self.session = session
        self.sessions = sessions
        self.redis = redis

    def at(self, *when: int) -> None:
        now = datetime(*when, tzinfo=UTC)
        self._monkeypatch.setattr(quota, "_utcnow", lambda: now)

    def license(self, start: datetime | None, ceiling: int = 10) -> None:
        info = SimpleNamespace(license_validated=start is not None, license_start_date=start)
        self._monkeypatch.setattr(licensing, "get_xtm_license_info", lambda **_kwargs: info)
        self._monkeypatch.setattr(quota, "get_xtm_agentic_ceilings", AsyncMock(return_value={"yearly": ceiling}))

    async def charge(self, times: int = 1) -> None:
        """The gate reads the year before each charge, as on every run."""
        for _ in range(times):
            await self.used()
            await increment_agentic_usage(None, db=self.session)

    async def used(self) -> int:
        (row,) = await platform_agentic_usage(self.session)
        return row["used"]

    async def seed(self, counts: dict[str, int], usage_type: str = "agentic") -> None:
        """Counters as the version before this one left them, saved and live."""
        for period, count in counts.items():
            self.session.add(QuotaGlobalUsage(usage_type=usage_type, period=period, count=count))
            self.redis.store[_global_usage_key(usage_type, period)] = count
        await self.session.commit()


@asynccontextmanager
async def _platform(monkeypatch) -> AsyncIterator[_Platform]:
    redis = _Redis()
    monkeypatch.setattr(quota, "redis_client", AsyncMock(return_value=redis))
    monkeypatch.setattr(quota, "_load_global_baseline", _REAL_LOAD_GLOBAL_BASELINE)
    monkeypatch.setattr(quota, "_load_license_year", _REAL_LOAD_LICENSE_YEAR)
    monkeypatch.setattr(quota, "resolve_quota_config", AsyncMock(return_value=None))
    monkeypatch.setattr(config.settings, "platform_mode", "xtm_one")
    async with scratch_database("licyear", tables=ALL_TABLES, extensions=("vector",)) as db, db.sessions() as session:
        session.add(PlatformSettings(id=uuid.uuid4(), created_at=_PLATFORM_CREATED))
        await session.commit()
        yield _Platform(monkeypatch, session, db.sessions, redis)


async def test_the_ceiling_holds_across_1_january_and_resets_on_the_anniversary(monkeypatch):
    async with _platform(monkeypatch) as platform:
        platform.license(_START, ceiling=5)
        platform.at(2026, 7, 1, 8)
        await platform.charge(3)
        platform.at(2026, 12, 31, 23)
        assert await platform.used() == 3

        platform.at(2027, 1, 1, 1)
        assert await platform.used() == 3, "1 January gives nothing back"
        await platform.charge(2)
        with pytest.raises(QuotaExceededError) as refused:
            await check_agentic_quota(platform.session, None)
        assert (refused.value.current, refused.value.period) == (5, "yearly")
        assert refused.value.resets_at == datetime(2027, 7, 1, tzinfo=UTC)
        assert refused.value.retry_after_seconds() == int(
            (datetime(2027, 7, 1, tzinfo=UTC) - datetime(2027, 1, 1, 1, tzinfo=UTC)).total_seconds()
        )

        platform.at(2027, 6, 30, 23)
        assert await platform.used() == 5
        platform.at(2027, 7, 1, 0, 1)
        await check_agentic_quota(platform.session, None)
        assert await platform.used() == 0
        await platform.charge()
        assert await platform.used() == 1


async def test_the_quota_panel_shows_the_anniversary(monkeypatch):
    async with _platform(monkeypatch) as platform:
        platform.license(_START)
        platform.at(2027, 1, 15)
        rows = {row["period"]: row for row in await get_agentic_quota_periods(platform.session, uuid.uuid4())}
        assert rows["yearly"]["scope"] == "global"
        assert rows["yearly"]["resets_at"] == "2027-07-01T00:00:00Z"
        assert rows["monthly"]["resets_at"] == "2027-02-01T00:00:00Z"
        assert rows["daily"]["resets_at"] == "2027-01-16T00:00:00Z"


async def test_a_reissue_with_more_packs_keeps_the_year_and_its_usage(monkeypatch):
    """A reissued license carries the contract's own start date."""
    async with _platform(monkeypatch) as platform:
        platform.license(_START, ceiling=3)
        platform.at(2026, 9, 1)
        await platform.charge(3)
        with pytest.raises(QuotaExceededError):
            await check_agentic_quota(platform.session, None)

        platform.license(_START, ceiling=6)
        await check_agentic_quota(platform.session, None)
        assert await platform.used() == 3


async def test_a_renewal_opens_a_new_year(monkeypatch):
    async with _platform(monkeypatch) as platform:
        platform.license(_START, ceiling=3)
        platform.at(2027, 3, 1)
        await platform.charge(3)

        platform.license(datetime(2027, 4, 15, tzinfo=UTC), ceiling=3)
        platform.at(2027, 4, 15, 9)
        await check_agentic_quota(platform.session, None)
        assert await platform.used() == 0


async def test_a_renewal_installed_early_counts_in_the_year_it_ends(monkeypatch):
    async with _platform(monkeypatch) as platform:
        platform.license(_START)
        platform.at(2027, 6, 1)
        await platform.charge(4)

        platform.license(datetime(2027, 7, 1, tzinfo=UTC))
        assert await platform.used() == 4
        await platform.charge()
        platform.at(2027, 7, 1, 1)
        assert await platform.used() == 0


async def test_a_license_of_29_february(monkeypatch):
    async with _platform(monkeypatch) as platform:
        platform.license(datetime(2028, 2, 29, tzinfo=UTC))
        platform.at(2029, 2, 27)
        await platform.charge(2)
        assert await platform.used() == 2
        platform.at(2029, 2, 28, 0, 1)
        assert await platform.used() == 0


async def test_no_license_counts_from_the_platform_creation_date(monkeypatch):
    async with _platform(monkeypatch) as platform:
        platform.license(None)
        platform.at(2027, 2, 27)
        await platform.charge(2)
        assert await platform.used() == 2
        platform.at(2027, 3, 1, 0, 1)
        assert await platform.used() == 0


_BEFORE = {"2026-05": 40, "2026-05-20": 40, "2026-07": 6, "2026-07-10": 6, "2026-12": 2, "2026-12-24": 2}


async def test_an_upgrade_before_1_january_carries_the_year_over(monkeypatch):
    async with _platform(monkeypatch) as platform:
        platform.license(_START)
        # 100 in the year, 60 of them before daily and monthly counts were kept.
        await platform.seed({**_BEFORE, "2026": 100})
        platform.at(2026, 12, 24, 12)
        assert await platform.used() == 8, "only what is known to be of this contract year"
        await platform.charge()
        assert await platform.used() == 9


async def test_an_upgrade_after_1_january_adds_both_calendar_years(monkeypatch):
    async with _platform(monkeypatch) as platform:
        platform.license(_START)
        await platform.seed({**_BEFORE, "2026": 100, "2027": 3, "2027-01": 3, "2027-01-05": 3})
        await platform.seed({"2026": 5, "2026-12": 1}, usage_type="sandbox")
        platform.at(2027, 1, 20)
        assert await platform.used() == 8 + 3 + 1


async def test_a_redis_loss_is_restored_from_postgresql(monkeypatch):
    async with _platform(monkeypatch) as platform:
        platform.license(_START)
        platform.at(2026, 11, 1)
        await platform.charge(3)
        await flush_quota_usage()
        platform.at(2027, 1, 10)
        await platform.charge(2)
        await flush_quota_usage()

        platform.redis.store.clear()
        assert await platform.used() == 5
        await platform.charge()
        assert await platform.used() == 6


async def test_a_pod_of_the_version_before_charges_the_same_year(monkeypatch):
    """It counts in the calendar-year counter alone, on both sides of the mark."""
    async with _platform(monkeypatch) as platform:
        platform.license(_START)
        platform.at(2026, 12, 24)
        await platform.seed({"2026": 4, "2026-12": 4, "2026-12-24": 4})
        assert await platform.used() == 4
        for period in ("yearly", "monthly", "daily"):
            await quota._count_global(platform.redis, "agentic", [period])
        assert await platform.used() == 5


async def test_a_refund_gives_the_action_back(monkeypatch):
    async with _platform(monkeypatch) as platform:
        platform.license(_START)
        platform.at(2026, 9, 1)
        await platform.charge(2)
        await refund_agentic_usage(None, db=platform.session)
        assert await platform.used() == 1


async def test_a_support_code_reset_zeroes_a_year_that_spans_two_calendar_years(monkeypatch):
    async with _platform(monkeypatch) as platform:
        platform.license(_START)
        platform.at(2026, 11, 1)
        await platform.charge(3)
        platform.at(2027, 1, 10)
        await platform.charge(2)
        await flush_quota_usage()

        counters = await reset_platform_quota_usage(platform.session, ["agentic"], ["yearly"])
        assert [row["previous_count"] for row in counters] == [5]
        assert await platform.used() == 0
        await platform.charge()
        assert await platform.used() == 1


async def test_racing_first_reads_write_one_mark(monkeypatch):
    async with _platform(monkeypatch) as platform:
        platform.license(_START)
        await platform.seed({"2026": 50, "2026-05": 50})
        platform.at(2026, 7, 1, 0, 1)

        async def _read() -> int:
            async with platform.sessions() as session:
                return (await platform_agentic_usage(session))[0]["used"]

        assert await asyncio.gather(*(_read() for _ in range(5))) == [0] * 5
        marks = (await platform.session.execute(select(QuotaLicenseYear))).scalars().all()
        assert {mark.usage_type: mark.count_at_start for mark in marks} == {"agentic": 50, "sandbox": 0}


@pytest.mark.parametrize(
    ("start", "expected"),
    [
        # Midnight: the first day counts, the month it cuts by its days alone.
        (datetime(2026, 7, 10, tzinfo=UTC), 7 + 9),
        # Mid-day: the first day may hold usage of the year before.
        (datetime(2026, 7, 10, 9, tzinfo=UTC), 4 + 9),
        # The first of a month: the month's own count, larger than its days.
        (datetime(2026, 7, 1, tzinfo=UTC), 20 + 9),
    ],
)
def test_usage_since_counts_whole_days_and_months(start, expected):
    saved = {"2026-06": 99, "2026-07": 20, "2026-07-10": 3, "2026-07-11": 4, "2026-08": 9, "2026-08-02": 1}
    assert usage_since(saved, start) == expected


def test_retry_after_is_never_under_a_minute(monkeypatch):
    now = datetime(2027, 6, 30, 23, 59, 50, tzinfo=UTC)
    monkeypatch.setattr(quota, "_utcnow", lambda: now)
    refused = QuotaExceededError("agentic", 1, 1, "yearly", resets_at=now + timedelta(seconds=10))
    assert refused.retry_after_seconds() == 60
