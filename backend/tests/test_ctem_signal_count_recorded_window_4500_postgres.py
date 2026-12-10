"""A past ``recorded_hour`` bucket stays the same across reads with ``recorded_since`` (#4500).

``recorded_hour`` / ``recorded_day`` bucket on ``created_at``; ``since`` filters on
``last_seen_at``, which moves forward with every re-sighting, so a past bucket read with
``since`` grows between reads. ``recorded_since`` / ``recorded_until`` filter on the same
``created_at`` the buckets read: a re-sighting never changes a past bucket.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

import app.models  # noqa: F401 - registers every mapper on Base.metadata
from app.models.ctem_signal import CtemSignal
from app.models.organization import Organization
from app.services import ctem_signals as signals
from tests.scratch_database import ALL_TABLES, scratch_database

pytestmark = pytest.mark.integration

HOUR = datetime(2026, 12, 8, 9, 0, tzinfo=UTC)
CUTOFF = HOUR + timedelta(hours=2)


@asynccontextmanager
async def _database() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    async with scratch_database("ctemrecorded4500", tables=ALL_TABLES, extensions=("vector",)) as db:
        yield db.sessions


async def _world(session: AsyncSession) -> uuid.UUID:
    """Four signals recorded at HOUR, seen days before; one recorded the hour after."""
    org = Organization(id=uuid.uuid4(), name="Org", role="primary")
    session.add(org)
    await session.flush()
    seen = HOUR - timedelta(days=3)
    for index, created in enumerate(
        (HOUR, HOUR + timedelta(minutes=10), HOUR + timedelta(minutes=20), HOUR, HOUR + timedelta(hours=1))
    ):
        session.add(
            CtemSignal(
                organization_id=org.id,
                trigger_path="code_flaw",
                lens="inside",
                source_provider="github",
                subject_kind="host",
                subject_ref=f"h{index}.corp.example",
                dedupe_key=f"inside:test:4500:{index}",
                state="watchlist",
                decision={},
                evidence={},
                first_seen_at=seen,
                observed_at=seen,
                last_seen_at=seen,
                recorded_via="listener",
                recorded_by="system",
                created_at=created,
            )
        )
    await session.commit()
    return org.id


def _hours(rows: list[dict[str, object]]) -> dict[object, object]:
    return {r["recorded_hour"]: r["count"] for r in rows}


async def test_a_past_recorded_hour_is_stable_across_a_re_sighting() -> None:
    async with _database() as sessions, sessions() as session:
        org = await _world(session)

        async def _read(**kwargs: object) -> dict[object, object]:
            _total, rows = await signals.count_signals(
                session, organization_id=org, recorded_by=None, group_by=["recorded_hour"], **kwargs
            )
            return _hours(rows)

        window = {"recorded_since": HOUR - timedelta(hours=1)}
        before = await _read(**window)
        by_last_seen_before = await _read(since=CUTOFF)
        bounded = await _read(recorded_since=HOUR, recorded_until=HOUR + timedelta(hours=1))

        # Two of the HOUR signals are seen again after the cutoff.
        await session.execute(
            update(CtemSignal)
            .where(
                CtemSignal.organization_id == org,
                CtemSignal.dedupe_key.in_(["inside:test:4500:0", "inside:test:4500:1"]),
            )
            .values(last_seen_at=CUTOFF + timedelta(hours=1))
        )
        await session.commit()
        after = await _read(**window)
        by_last_seen_after = await _read(since=CUTOFF)

    key = HOUR.isoformat()
    next_key = (HOUR + timedelta(hours=1)).isoformat()
    assert before == {key: 4, next_key: 1}
    assert after == before
    assert bounded == {key: 4}
    # ``since`` keeps its last-seen meaning: the re-sighted signals enter the window.
    assert by_last_seen_before == {}
    assert by_last_seen_after == {key: 2}
