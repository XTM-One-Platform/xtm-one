"""#3158: the Signals list paged on the server, with facet counts equal to the server totals.

Against a scratch PostgreSQL (pytest.mark.integration): several trigger paths and
sources, the facets per path and per source each under the other filter (the
faceted count of the Filters panel), the state counts untouched by the table's
filters, the compact row (no decision record), the search and the sorts.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import cast

import pytest
from sqlalchemy import Table, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

import app.models  # noqa: F401 - registers every mapper on Base.metadata
from app.models.ctem_signal import CtemSignal
from app.models.organization import Organization
from app.services import ctem_signals as signals
from app.services.ctem.cases import signal_record
from tests.scratch_database import scratch_database, with_referenced_tables

pytestmark = pytest.mark.integration

T0 = datetime(2026, 11, 30, 6, 0, tzinfo=UTC)
#: (trigger path, source provider, how many signals, state)
SEED = (
    ("new_vulnerability", "opencti", 7, "watchlist"),
    ("new_vulnerability", "tenable", 3, "to_validate"),
    ("surface_drift", "shodan", 5, "to_validate"),
    ("new_exposure", "shodan", 2, "watchlist"),
)


@asynccontextmanager
async def _database() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    tables = with_referenced_tables([cast(Table, CtemSignal.__table__)])
    async with scratch_database("ctemsignalpage", tables=tables) as db:
        yield db.sessions


async def _seeded(session: AsyncSession) -> uuid.UUID:
    org = Organization(id=uuid.uuid4(), name="A", role="primary", relationship=None)
    session.add(org)
    await session.flush()
    n = 0
    for path, provider, count, state in SEED:
        kind = "vulnerability" if path == "new_vulnerability" else "asset"
        for _ in range(count):
            n += 1
            row, _ = await signal_record.record_signal(
                session,
                organization_id=org.id,
                signal=signals.SignalInput(
                    path,
                    provider,
                    kind,
                    f"ref-{n:03d}",
                    subject_label=f"Subject {n:03d}",
                    evidence={"link": f"https://x/{n}"},
                ),
                recorded_via="api",
                recorded_by="u1",
                now=T0 + timedelta(minutes=n),
            )
            row.state = state
            row.decision = {"outcome": state, "reason_code": "below_threshold", "related": ["x" * 2000] * 10}
    await session.commit()
    return org.id


async def test_facets_equal_the_server_totals_per_path_and_per_source() -> None:
    async with _database() as sessions, sessions() as session:
        org = await _seeded(session)
        whole = await signals.signal_facets(session, organization_id=org, recorded_by=None)
        drift = await signals.signal_facets(
            session, organization_id=org, recorded_by=None, trigger_path=["surface_drift"]
        )
        shodan_watch = await signals.signal_facets(
            session, organization_id=org, recorded_by=None, state="watchlist", source_provider=["shodan"]
        )
        exposure_watch = await signals.signal_facets(
            session, organization_id=org, recorded_by=None, state="watchlist", trigger_path=["new_exposure"]
        )
        searched = await signals.signal_facets(
            session, organization_id=org, recorded_by=None, state="to_validate", q="Subject 008"
        )
        rows = (await session.execute(select(CtemSignal))).scalars().all()
    by_path: dict[str, int] = {}
    by_source: dict[str, int] = {}
    for row in rows:
        by_path[row.trigger_path] = by_path.get(row.trigger_path, 0) + 1
        by_source[row.source_provider] = by_source.get(row.source_provider, 0) + 1
    # Every path and every source counted, whatever a page would hold.
    assert whole["trigger_path"] == by_path
    assert whole["source"] == by_source == {"opencti": 7, "tenable": 3, "shodan": 7}
    # The source facet is counted under the path filter, the path facet never under its own filter;
    # a source the path filter keeps none of stays listed at 0 (UX round 1 of #3165).
    assert drift["source"] == {"shodan": 5, "opencti": 0, "tenable": 0}
    assert drift["trigger_path"] == by_path
    # Only the sources of the state are listed, each at 0 when the path filter or the search keeps none.
    assert exposure_watch["source"] == {"shodan": 2, "opencti": 0}
    assert searched["source"] == {"tenable": 1, "shodan": 0}
    # The path facet under the state and the source; the state counts ignore the table's filters.
    assert shodan_watch["trigger_path"] == {"new_exposure": 2}
    assert shodan_watch["state"]["watchlist"] == 9 and shodan_watch["state"]["to_validate"] == 8


async def test_one_page_of_compact_rows_with_several_values_search_and_sort() -> None:
    async with _database() as sessions, sessions() as session:
        org = await _seeded(session)
        page, total, counts = await signals.list_signals(
            session,
            organization_id=org,
            recorded_by=None,
            trigger_path=["new_vulnerability", "new_exposure"],
            source_provider=["OpenCTI", "shodan"],
            limit=3,
            compact=True,
        )
        rest, _, _ = await signals.list_signals(
            session,
            organization_id=org,
            recorded_by=None,
            trigger_path=["new_vulnerability", "new_exposure"],
            source_provider=["opencti", "shodan"],
            limit=25,
            offset=3,
            compact=True,
        )
        found, n_found, _ = await signals.list_signals(
            session, organization_id=org, recorded_by=None, q="subject 01", sort="subject", direction="asc"
        )
        by_name, _, _ = await signals.list_signals(session, organization_id=org, recorded_by=None, q="Tenable")
    assert total == 9 and counts["watchlist"] == 9
    # Newest sighting first, no row twice across pages.
    seen = [r["last_seen_at"] for r in page + rest]
    assert seen == sorted(seen, reverse=True) and len({r["id"] for r in page + rest}) == 9
    first = page[0]
    assert first["decision"] == {"outcome": "watchlist", "reason_code": "below_threshold"}
    assert first["evidence"] == {"link": "https://x/17"}
    assert len(str(first)) < 1500
    # "subject 01" finds Subject 010 to 017.
    assert n_found == 8 and [r.subject_label for r in found][:2] == ["Subject 010", "Subject 011"]
    assert {r.source_provider for r in by_name} == {"tenable"}


async def test_a_cves_world_and_inside_signals_read_as_two_rows_with_lens_and_product() -> None:
    """#4439: the world signal reads "published", the inside one names its product family."""
    async with _database() as sessions, sessions() as session:
        org = Organization(id=uuid.uuid4(), name="A", role="primary", relationship=None)
        session.add(org)
        await session.flush()
        for lens, evidence, key in (
            ("world", {"cve": "CVE-2026-1"}, "new_vulnerability:opencti:v1"),
            ("inside", {"cve": "CVE-2026-1", "software": ["dcs for windows"]}, "CVE-2026-1|dcs for windows"),
        ):
            await signal_record.record_signal(
                session,
                organization_id=org.id,
                signal=signals.SignalInput(
                    "new_vulnerability",
                    "opencti",
                    "vulnerability",
                    "CVE-2026-1",
                    lens=lens,
                    evidence=evidence,
                    dedupe_key=key,
                ),
                recorded_via="api",
                recorded_by="u1",
                now=T0,
            )
        await session.commit()
        page, total, _ = await signals.list_signals(session, organization_id=org.id, recorded_by=None, compact=True)
    assert total == 2
    by_lens = {r["lens"]: r for r in page}
    # #6237: one Signal type per path, the filter's label, whatever the lens or the decision (the lens is its icon).
    assert by_lens["world"]["trigger_path_label"] == "New vulnerability on a running version"
    assert by_lens["world"]["evidence"] == {}
    assert by_lens["inside"]["trigger_path_label"] == "New vulnerability on a running version"
    assert by_lens["inside"]["evidence"] == {"software": ["dcs for windows"]}


def test_the_path_label_follows_the_lens_and_falls_back_to_the_catalog() -> None:
    assert signals.signal_path_label("new_vulnerability", "world") == "New vulnerability published"
    assert signals.signal_path_label("new_vulnerability", "inside") == "New vulnerability on a running version"
    assert signals.signal_path_label("new_exposure", "world") == "New exposure"
    assert signals.signal_path_label("bogus", None) == ""


async def test_an_unknown_path_in_a_list_is_refused() -> None:
    async with _database() as sessions, sessions() as session:
        org = await _seeded(session)
        with pytest.raises(signals.SignalError):
            await signals.list_signals(
                session, organization_id=org, recorded_by=None, trigger_path=["new_exposure", "bogus"]
            )
