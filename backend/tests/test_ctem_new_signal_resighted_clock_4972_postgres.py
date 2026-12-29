# SPDX-License-Identifier: Apache-2.0
"""#4972: a ``new`` signal re-sighted within the grace still reaches the recheck.

``recheck_new`` and ``count_new_backlog`` selected on ``updated_at``, which every re-sighting moves: a
signal recorded again every minute never aged past the 10-minute grace and stayed ``new`` (and out of
the backlog count) for as long as it was seen. The recheck now selects on ``gate_attempted_at``, set at
the first sighting and moved by a decision attempt only, ``updated_at`` read for a row an older build wrote.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any, cast

import pytest
from sqlalchemy import Table, select, update
from sqlalchemy.ext.asyncio import async_sessionmaker

import app.models  # noqa: F401 - registers every mapper on Base.metadata
from app.models.ctem_signal import CtemSignal
from app.models.organization import Organization
from app.services.ctem.cases import signal_record
from app.services.ctem.scoping import scope_gate_store as store
from app.services.ctem.signals import signals
from tests.scratch_database import scratch_database, with_referenced_tables

pytestmark = pytest.mark.integration

T0 = datetime(2026, 12, 11, 6, 0, tzinfo=UTC)
GRACE = store.UNDECIDED_GRACE


@asynccontextmanager
async def _database() -> AsyncIterator[async_sessionmaker[Any]]:
    tables = with_referenced_tables([cast(Table, CtemSignal.__table__)])
    async with scratch_database("ctemgateclk", tables=tables) as db:
        yield db.sessions


async def _org(session: Any) -> uuid.UUID:
    org = Organization(id=uuid.uuid4(), name="A", role="primary", relationship=None)
    session.add(org)
    await session.flush()
    return org.id


def _vuln(**kw: Any) -> signals.SignalInput:
    base: dict[str, Any] = {
        "trigger_path": "new_vulnerability",
        "source_provider": "opencti",
        "source_external_id": "rel-browser",
        "subject_kind": "vulnerability",
        "subject_ref": "CVE-2026-0001",
        "evidence": {"cve": "CVE-2026-0001", "software": "browser 1"},
    }
    base.update(kw)
    return signals.SignalInput(**base)


async def _record_every_minute(session: Any, org: uuid.UUID, minutes: int) -> CtemSignal:
    """The same key recorded at T0, then once a minute for *minutes* minutes, one commit each."""
    row: CtemSignal | None = None
    for minute in range(minutes + 1):
        at = T0 + timedelta(minutes=minute)
        row, _ = await signal_record.record_signal(
            session,
            organization_id=org,
            signal=_vuln(evidence={"cve": "CVE-2026-0001", "software": f"browser {minute % 3}"}),
            recorded_via="listener",
            recorded_by="system",
            now=at,
        )
        await session.commit()
    assert row is not None
    return row


async def _selected(session: Any, at: datetime, monkeypatch: pytest.MonkeyPatch) -> list[uuid.UUID]:
    """The ids ``recheck_new`` hands to the decision step at *at* (the decision itself stubbed)."""
    seen: list[uuid.UUID] = []

    async def _decide(_db: Any, rows: list[Any], **_kw: Any) -> dict[str, int]:
        seen.extend(r.id for r in rows)
        return {}

    monkeypatch.setattr(store, "_decide_again", _decide)
    await store.recheck_new(session, now=at, batch=50)
    return seen


async def test_a_signal_re_sighted_every_minute_for_an_hour_reaches_the_recheck(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _database() as sessions, sessions() as session:
        org = await _org(session)
        row = await _record_every_minute(session, org, 60)
        last = T0 + timedelta(minutes=60)
        # Before #4972 the last sighting (one minute ago) kept updated_at inside the grace: never selected.
        assert row.updated_at == last
        assert await _selected(session, last + timedelta(minutes=1), monkeypatch) == [row.id]
        # The backlog count sees it too, while it is still being sighted.
        assert await store.count_new_backlog(session, now=last + timedelta(minutes=1)) == 1


async def test_a_re_sighting_never_moves_the_recheck_clock_state_decision_or_case() -> None:
    async with _database() as sessions, sessions() as session:
        org = await _org(session)
        first, created = await signal_record.record_signal(
            session, organization_id=org, signal=_vuln(), recorded_via="listener", recorded_by="system", now=T0
        )
        await session.commit()
        assert created and first.gate_attempted_at == T0
        first.state = "watchlist"
        first.decision = {"outcome": "watchlist", "reason_code": "below_threshold"}
        await session.commit()
        again = await _record_every_minute(session, org, 5)
        stored = (await session.execute(select(CtemSignal))).scalars().one()
    assert again.id == first.id == stored.id
    assert stored.gate_attempted_at == T0
    assert stored.updated_at == T0 + timedelta(minutes=5)
    assert stored.state == "watchlist" and stored.case_id is None
    assert stored.decision == {"outcome": "watchlist", "reason_code": "below_threshold"}


async def test_no_sighting_is_lost_while_the_clock_stands_still() -> None:
    async with _database() as sessions, sessions() as session:
        org = await _org(session)
        row = await _record_every_minute(session, org, 30)
        stored = (await session.execute(select(CtemSignal).where(CtemSignal.id == row.id))).scalars().one()
    assert stored.seen_count == 31
    assert stored.last_seen_at == T0 + timedelta(minutes=30)
    assert stored.first_seen_at == T0
    assert stored.evidence["software"] == "browser 0"  # minute 30: the latest sighting's facts merged in


async def test_a_fresh_signal_waits_its_grace_and_an_attempt_restarts_it(monkeypatch: pytest.MonkeyPatch) -> None:
    async with _database() as sessions, sessions() as session:
        org = await _org(session)
        row, _ = await signal_record.record_signal(
            session, organization_id=org, signal=_vuln(), recorded_via="listener", recorded_by="system", now=T0
        )
        await session.commit()
        assert await _selected(session, T0 + GRACE - timedelta(seconds=1), monkeypatch) == []
        assert await store.count_new_backlog(session, now=T0 + GRACE - timedelta(seconds=1)) == 0
        assert await _selected(session, T0 + GRACE + timedelta(seconds=1), monkeypatch) == [row.id]
        # A failed or deferred attempt moves the clock: the row waits one grace before the next try.
        attempt = T0 + GRACE + timedelta(seconds=1)
        store.mark_gate_attempt(row, attempt)
        await session.commit()
        assert row.updated_at == attempt
        assert await _selected(session, attempt + GRACE - timedelta(seconds=1), monkeypatch) == []
        assert await _selected(session, attempt + GRACE + timedelta(seconds=1), monkeypatch) == [row.id]


async def test_a_row_an_older_build_wrote_is_read_by_its_updated_at(monkeypatch: pytest.MonkeyPatch) -> None:
    async with _database() as sessions, sessions() as session:
        org = await _org(session)
        row, _ = await signal_record.record_signal(
            session, organization_id=org, signal=_vuln(), recorded_via="listener", recorded_by="system", now=T0
        )
        await session.commit()
        # No column before #4972: the migration adds it null, with no backfill.
        await session.execute(
            update(CtemSignal).where(CtemSignal.id == row.id).values(gate_attempted_at=None, updated_at=T0)
        )
        await session.commit()
        assert await _selected(session, T0 + GRACE - timedelta(seconds=1), monkeypatch) == []
        assert await _selected(session, T0 + GRACE + timedelta(seconds=1), monkeypatch) == [row.id]
        assert await store.count_new_backlog(session, now=T0 + GRACE + timedelta(seconds=1)) == 1
