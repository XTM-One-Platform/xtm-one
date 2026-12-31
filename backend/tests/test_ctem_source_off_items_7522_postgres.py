# SPDX-License-Identifier: Apache-2.0

"""#7522 against a scratch PostgreSQL: a later sighting corrects the source an agent got wrong, and nothing else."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any, cast

import pytest
from sqlalchemy import Table
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

import app.models  # noqa: F401 - registers every mapper on Base.metadata
from app.models.ctem_signal import CtemSignal
from app.models.integration import Integration
from app.models.oauth_default import OAuthDefault
from app.models.organization import Organization
from app.services.ctem.cases import signal_record
from app.services.ctem.signals import signal_filter_keys, signals
from tests.scratch_database import scratch_database, with_referenced_tables

pytestmark = pytest.mark.integration

T0 = datetime(2026, 12, 22, 6, 0, tzinfo=UTC)
WRITTEN = "Microsoft Defender hunt for the analyst, 22 Dec 2026"


@asynccontextmanager
async def _database() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    models: list[Any] = [CtemSignal, Integration, OAuthDefault]
    tables = with_referenced_tables([cast(Table, m.__table__) for m in models])
    async with scratch_database("ctemsourceoff", tables=tables) as db:
        async with db.sessions() as session:
            await (await session.connection()).run_sync(signal_filter_keys.install)  # the trigger of source_keys
            await session.commit()
        yield db.sessions


async def _seed(session: AsyncSession, status: str | None) -> uuid.UUID:
    org = Organization(id=uuid.uuid4(), name="A", role="primary", relationship=None)
    session.add(org)
    if status:
        session.add(Integration(name="Defender", provider="defender", status=status))
    await session.flush()
    return org.id


async def _record(
    session: AsyncSession, org: uuid.UUID, source: str, *, via: str = "tool", days: int = 0, external: str | None = None
) -> CtemSignal:
    given = signals.SignalInput(
        "new_exposure",
        source,
        "asset",
        "srv-1",
        source_external_id=external,
        evidence={"summary": "seen"},
        dedupe_key="same",
    )
    row, _ = await signal_record.record_signal(
        session,
        organization_id=org,
        signal=signals.agent_signal(given),
        recorded_via=via,
        recorded_by="user-1",
        now=T0 + timedelta(days=days),
    )
    return row


async def test_the_agent_that_names_the_integration_it_read_corrects_the_source_and_nothing_else() -> None:
    async with _database() as sessions, sessions() as session:
        org = await _seed(session, "connected")
        first = await _record(session, org, "opencti")
        first.state = "watchlist"
        first.decision = {"outcome": "watchlist"}
        await session.flush()
        again = await _record(session, org, WRITTEN, days=1)
        await session.refresh(again, ["source_keys"])
        assert again.id == first.id and again.seen_count == 2
        assert again.source_provider == "defender" and again.source_keys == ["defender"]
        assert again.evidence["source_written"] == WRITTEN.lower()
        assert again.state == "watchlist" and again.decision == {"outcome": "watchlist"} and again.case_id is None
        assert again.gate_fields_changed is False


@pytest.mark.parametrize("status", [None, "error"])
async def test_an_integration_that_is_not_connected_corrects_nothing(status: str | None) -> None:
    async with _database() as sessions, sessions() as session:
        org = await _seed(session, status)
        await _record(session, org, "opencti")
        assert (await _record(session, org, "defender", days=1)).source_provider == "opencti"


@pytest.mark.parametrize(("via", "external"), [("listener", None), ("tool", "object-1")])
async def test_a_source_that_delivered_the_signal_or_its_object_stays(via: str, external: str | None) -> None:
    async with _database() as sessions, sessions() as session:
        org = await _seed(session, "connected")
        await _record(session, org, "opencti", via=via, external=external)
        assert (await _record(session, org, "defender", days=1)).source_provider == "opencti"


async def test_the_signals_an_agent_recorded_are_counted_apart() -> None:
    async with _database() as sessions, sessions() as session:
        org = await _seed(session, None)
        await _record(session, org, "opencti")
        found = await signals.activity_by_path(session, organization_id=org, recorded_by=None, since=T0)
        # Created now, seen at T0: both are in the window.
        assert found["new_exposure"][("opencti", "")]["agents_30d"] == 1
