# SPDX-License-Identifier: Apache-2.0

"""#6855 against a scratch PostgreSQL: the Sources rows, the Source facet and the counts read the same signals."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any, cast

import pytest
from sqlalchemy import Table, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

import app.models  # noqa: F401 - registers every mapper on Base.metadata
from app.models.ctem_signal import CtemSignal
from app.models.organization import Organization
from app.services.ctem.cases import signal_record
from app.services.ctem.signals import signals
from app.services.ctem.surface import attack_surface as surface
from tests.scratch_database import scratch_database, with_referenced_tables

pytestmark = pytest.mark.integration

T0 = datetime(2026, 12, 20, 6, 0, tzinfo=UTC)
SINCE = T0 - timedelta(days=1)


@asynccontextmanager
async def _database() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    tables = with_referenced_tables([cast(Table, CtemSignal.__table__)])
    async with scratch_database("ctemjoined", tables=tables) as db:
        yield db.sessions


async def _organization(session: AsyncSession) -> uuid.UUID:
    org = Organization(id=uuid.uuid4(), name="A", role="primary", relationship=None)
    session.add(org)
    await session.flush()
    return org.id


async def _pass(session: AsyncSession, org: uuid.UUID, saw: list[str], host: str, at: datetime) -> CtemSignal:
    """One finding of the attack surface pass, recorded as the pass records it."""
    finding = surface.Finding("new_exposure", host, "answers on 443/tcp", "port:443/tcp", {})
    await surface._record_findings(
        session,
        organization_id=org,
        findings=[finding],
        rows={},
        provider="+".join(saw),
        at=at,
        excluded={},
        seen_by={host: saw},
        counts={},
        hold=True,  # recorded for review: no gate run, the recording alone is under test
    )
    stored = select(CtemSignal).where(CtemSignal.organization_id == org, CtemSignal.dedupe_key == finding.dedupe_key)
    return (await session.execute(stored)).scalar_one()


async def _rows(session: AsyncSession, org: uuid.UUID, sources: list[tuple[str, str]]) -> dict[Any, dict[str, Any]]:
    activity = await signals.activity_by_path(session, organization_id=org, recorded_by=None, since=SINCE)
    # One path under test, so its rows are the rows of the source.
    (seen,) = activity.values()
    return signals.attribute_signals(sources, seen)


async def test_each_row_equals_the_source_facet_over_the_same_window() -> None:
    async with _database() as sessions, sessions() as session:
        org = await _organization(session)
        for n in range(3):
            await _pass(session, org, ["shodan", "censys"], f"both-{n}.example.com", T0 + timedelta(hours=9))
        await _pass(session, org, ["shodan"], "one.example.com", T0)
        await _pass(session, org, ["censys"], "two.example.com", T0)
        rows = await _rows(session, org, [("shodan", "s-1"), ("censys", "c-1")])
        facets = await signals.signal_facets(session, organization_id=org, recorded_by=None, recorded_since=SINCE)
        total, _counts = await signals.count_signals(
            session, organization_id=org, recorded_by=None, group_by=["source"], recorded_since=SINCE
        )
    newest = (T0 + timedelta(hours=9)).isoformat()
    assert rows[("shodan", "s-1")] == {"signals_30d": 4, "agents_30d": 0, "last_signal_at": newest}
    assert rows[("censys", "c-1")] == {"signals_30d": 4, "agents_30d": 0, "last_signal_at": newest}
    assert facets["source"] == {"shodan": 4, "censys": 4}
    # The distinct signals of the tile: the rows add up to more.
    assert total == 5


async def test_a_provider_that_sees_a_known_finding_later_joins_its_source() -> None:
    async with _database() as sessions, sessions() as session:
        org = await _organization(session)
        first = await _pass(session, org, ["shodan"], "h.example.com", T0)
        again = await _pass(session, org, ["shodan", "censys"], "h.example.com", T0 + timedelta(days=1))
        assert again.id == first.id
        assert again.source_provider == "shodan+censys"
        # Seen by one of them only the next time: nobody is taken off.
        last = await _pass(session, org, ["censys"], "h.example.com", T0 + timedelta(days=2))
        assert last.source_provider == "shodan+censys"
        rows = await _rows(session, org, [("shodan", "s-1"), ("censys", "c-1")])
        facets = await signals.signal_facets(session, organization_id=org, recorded_by=None)
        _listed, filtered, _by = await signals.list_signals(
            session, organization_id=org, recorded_by=None, source_provider=["censys"]
        )
    assert [r["signals_30d"] for r in rows.values()] == [1, 1]
    assert facets["source"] == {"shodan": 1, "censys": 1}
    assert filtered == 1


async def test_any_other_sighting_keeps_the_first_source() -> None:
    async with _database() as sessions, sessions() as session:
        org = await _organization(session)
        stored = []
        for provider in ("shodan", "censys"):
            row, _created = await signal_record.record_signal(
                session,
                organization_id=org,
                signal=signals.SignalInput("new_exposure", provider, "asset", "h", dedupe_key="same"),
                recorded_via="listener",
                recorded_by=signals.SYSTEM_ACTOR,
                now=T0,
            )
            stored.append((row.id, row.source_provider))
    assert stored[0] == stored[1]


async def test_a_signal_two_integrations_delivered_counts_on_both() -> None:
    async with _database() as sessions, sessions() as session:
        org = await _organization(session)
        for alert, integrations in (("1", ("I-1", "i-2")), ("2", ("i-2",)), ("3", ("i-2", "i-2"))):
            for integration in integrations:
                await signal_record.record_signal(
                    session,
                    organization_id=org,
                    signal=signals.SignalInput(
                        "code_flaw",
                        "github",
                        "code",
                        "org/repo",
                        source_external_id=alert,
                        evidence={signals.INTEGRATION_EVIDENCE: integration},
                    ),
                    recorded_via="listener",
                    recorded_by=signals.SYSTEM_ACTOR,
                    now=T0,
                )
        rows = await _rows(session, org, [("github", "i-1"), ("github", "i-2")])
    assert {key[1]: row["signals_30d"] for key, row in rows.items()} == {"i-1": 1, "i-2": 3}
