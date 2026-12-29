"""#5629 (UX round 1 B1 of #5638): one Source facet and filter per integration, old spellings included.

Signals stored before #5629 keep the provider as an agent wrote it (``microsoft_defender_tvm``,
"microsoft defender vuln management"); a new one is stored as ``defender``. Against a scratch
PostgreSQL (pytest.mark.integration): the facet counts all three under ``defender``, and a filter
on ``defender`` keeps all three, in the list, the facets and the counts.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import cast

import pytest
from sqlalchemy import Table
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

import app.models  # noqa: F401 - registers every mapper on Base.metadata
from app.models.ctem_signal import CtemSignal
from app.models.organization import Organization
from app.services import ctem_signals as signals
from app.services.ctem.cases import signal_record
from tests.scratch_database import scratch_database, with_referenced_tables

pytestmark = pytest.mark.integration

T0 = datetime(2026, 12, 15, 6, 0, tzinfo=UTC)
#: The stored source of each seeded signal: two spellings written before #5629, then the new key.
STORED = ("microsoft_defender_tvm", "microsoft defender vuln management", "defender", "shodan")


@asynccontextmanager
async def _database() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    tables = with_referenced_tables([cast(Table, CtemSignal.__table__)])
    async with scratch_database("ctemsigcanon", tables=tables) as db:
        yield db.sessions


async def _seeded(session: AsyncSession) -> uuid.UUID:
    org = Organization(id=uuid.uuid4(), name="A", role="primary", relationship=None)
    session.add(org)
    await session.flush()
    for n, stored in enumerate(STORED, start=1):
        row, _ = await signal_record.record_signal(
            session,
            organization_id=org.id,
            signal=signals.SignalInput(
                "new_vulnerability",
                "shodan" if stored == "shodan" else "defender",
                "vulnerability",
                f"ref-{n:03d}",
                subject_label=f"Subject {n:03d}",
                evidence={"link": f"https://x/{n}"},
            ),
            recorded_via="api",
            recorded_by="u1",
            now=T0 + timedelta(minutes=n),
        )
        # The row as it was stored before #5629 wrote the canonical key.
        row.source_provider = stored
    await session.commit()
    return org.id


async def test_old_spellings_count_and_filter_under_one_integration() -> None:
    async with _database() as sessions, sessions() as session:
        org = await _seeded(session)
        facets = await signals.signal_facets(session, organization_id=org, recorded_by=None)
        picked = await signals.signal_facets(
            session, organization_id=org, recorded_by=None, source_provider=["defender"]
        )
        rows, total, _counts = await signals.list_signals(
            session, organization_id=org, recorded_by=None, source_provider=["defender"]
        )
        counted, _rows = await signals.count_signals(
            session, organization_id=org, recorded_by=None, group_by=["trigger_path"], source_provider="defender"
        )
    assert facets["source"] == {"defender": 3, "shodan": 1}
    assert sum(picked["trigger_path"].values()) == 3
    assert total == 3
    assert {r.source_provider for r in rows} == set(STORED) - {"shodan"}
    assert counted == 3


def test_a_stored_spelling_reads_as_its_integration_key() -> None:
    assert signals.stored_provider_keys("microsoft_defender_tvm") == ["defender"]
    assert signals.stored_provider_keys("microsoft defender vuln management") == ["defender"]
    assert signals.stored_provider_keys("defender") == ["defender"]
    assert signals.stored_provider_keys("shodan+censys") == ["shodan", "censys"]
    assert signals.stored_provider_keys("mde+defender") == ["defender"]
    assert signals.stored_provider_keys("manual") == ["manual"]
    assert signals.stored_provider_keys("opencti") == ["opencti"]
    assert signals.stored_provider_keys("") == []
