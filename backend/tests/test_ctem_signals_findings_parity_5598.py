# SPDX-License-Identifier: Apache-2.0

"""Signals and findings side by side on the signals configuration (#5598).

Each added source carries its signals of 30 days on the Overview's definition (recorded since the window start, by
provider and delivering integration), so the Sources table, the tiles and Top sources add up; the Overview reads the
findings first seen per day as one aggregate.
"""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime
from types import SimpleNamespace
from typing import Any, cast

from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import AsyncSession

import app.models  # noqa: F401 - registers every mapper on Base.metadata
from app.services import exposure_findings as ef
from app.services.ctem.signals import signals
from app.services.ctem.sources import added_sources as added

ORG = uuid.uuid4()
AT = datetime(2026, 12, 14, 6, 1, tzinfo=UTC)
EARLIER = datetime(2026, 12, 10, 9, 0, tzinfo=UTC)


class _Db:
    def __init__(self, rows: list[tuple[Any, ...]]) -> None:
        self.rows = rows
        self.statements: list[Any] = []

    async def execute(self, stmt: Any) -> Any:
        self.statements.append(stmt)
        return SimpleNamespace(all=lambda: self.rows)


def _sql(stmt: Any) -> str:
    return str(stmt.compile(dialect=postgresql.dialect()))


async def test_signals_by_integration_count_the_recorded_ones_per_provider_and_integration() -> None:
    db = _Db([("defender", "i-1", "p", 7, AT, 2), ("opencti", "", "p", 3, EARLIER, 0), (None, "x", "p", 1, AT, 0)])
    out = await signals.activity_by_path(cast(AsyncSession, db), organization_id=ORG, recorded_by=None, since=EARLIER)
    assert out["p"] == {
        ("defender", "i-1"): {"signals_30d": 7, "agents_30d": 2, "last_signal_at": AT.isoformat()},
        ("opencti", ""): {"signals_30d": 3, "agents_30d": 0, "last_signal_at": EARLIER.isoformat()},
    }
    sql = _sql(db.statements[0])
    # Bounded by the last-seen index, counted on the creation time the Overview's tile and Top sources read.
    assert "ctem_signals.last_seen_at >=" in sql
    assert "FILTER (WHERE ctem_signals.created_at >=" in sql
    assert "ctem_signals.evidence ->>" in sql
    assert "xtm_integration_id" in db.statements[0].compile(dialect=postgresql.dialect()).params.values()
    assert "GROUP BY lower(ctem_signals.source_provider)" in sql


def test_signals_attribute_to_their_integration_then_to_the_provider_source() -> None:
    sources = [("defender", "I-1"), ("defender", "i-2"), ("opencti", ""), ("github", "g-1")]
    activity = {
        ("defender", "i-1"): {"signals_30d": 5, "last_signal_at": "2026-12-14T00:00:00+00:00"},
        ("defender", ""): {"signals_30d": 2, "last_signal_at": "2026-12-15T00:00:00+00:00"},
        ("opencti", "old-integration"): {"signals_30d": 4, "last_signal_at": "2026-12-13T00:00:00+00:00"},
        ("opencti", ""): {"signals_30d": 6, "last_signal_at": "2026-12-12T00:00:00+00:00"},
        ("github", ""): {"signals_30d": 3, "last_signal_at": None},
        ("shodan", ""): {"signals_30d": 9, "last_signal_at": None},
    }
    rows = signals.attribute_signals(sources, activity)
    # Its own integration; a signal naming none with two Defender integrations has no single home and is not guessed.
    assert rows[("defender", "i-1")] == {
        "signals_30d": 5,
        "agents_30d": 0,
        "last_signal_at": "2026-12-14T00:00:00+00:00",
    }
    assert rows[("defender", "i-2")] == {"signals_30d": 0, "agents_30d": 0, "last_signal_at": None}
    # The provider's source without an integration takes every signal of the provider.
    assert rows[("opencti", "")] == {"signals_30d": 10, "agents_30d": 0, "last_signal_at": "2026-12-13T00:00:00+00:00"}
    # The provider's only source takes the signals that name no integration.
    assert rows[("github", "g-1")]["signals_30d"] == 3
    # A provider with no added source is not a row.
    assert ("shodan", "") not in rows


def test_the_sources_sort_on_signals_and_last_signal() -> None:
    assert {"signals", "last_signal"} <= set(added.SORT_KEYS)
    rows = [
        {"name": "a", "provider": "p", "integration_id": "1", "signals_30d": 2, "last_signal_at": "2026-12-01"},
        {"name": "b", "provider": "p", "integration_id": "2", "signals_30d": 9, "last_signal_at": None},
    ]
    assert [r["name"] for r in added.sort_rows(rows, "signals:desc")] == ["b", "a"]
    assert [r["name"] for r in added.sort_rows(rows, "last_signal:desc")] == ["a", "b"]


def test_the_sources_page_carries_signals_with_the_signals_list_visibility() -> None:
    import inspect

    params = inspect.signature(added.list_sources).parameters
    assert {"signals_reader", "signals_since", "with_signals"} <= set(params)
    assert "signals_30d" in (added.list_sources.__doc__ or "")


MIDNIGHT = datetime(2026, 12, 10, tzinfo=UTC)


async def test_findings_by_day_is_one_aggregate_of_the_counts_kept_on_write_6248() -> None:
    db = _Db([(date(2026, 12, 14), "vulnerability", "defender", 12, 3), (None, "secret", "github", 1, 0)])
    rows = await ef.findings_by_day(cast(AsyncSession, db), ORG, since=MIDNIGHT)
    assert rows == [
        {"day": "2026-12-14T00:00:00+00:00", "kind": "vulnerability", "provider": "defender", "count": 12, "closed": 3}
    ]
    # A window from a UTC midnight is one statement on the counts, never a scan of the findings.
    (stmt,) = db.statements
    sql = _sql(stmt)
    assert "FROM exposure_finding_counts" in sql and "exposure_findings" not in sql.replace(
        "exposure_finding_counts", ""
    )
    assert "GROUP BY" in sql


async def test_findings_by_day_counts_the_first_seen_already_closed_5698() -> None:
    """#5698: every state counts as first seen, and ``closed`` says how many of them are no longer open."""
    db = _Db(
        [
            (date(2026, 12, 14), "vulnerability", "defender", 232, 14),
            # A finding with no integration counts as first seen too; none of these is closed.
            (date(2026, 12, 13), "secret", "x", 3, None),
        ]
    )
    rows = await ef.findings_by_day(cast(AsyncSession, db), ORG, since=MIDNIGHT)
    assert [(r["day"][:10], r["count"], r["closed"]) for r in rows] == [("2026-12-13", 3, 0), ("2026-12-14", 232, 14)]


async def test_findings_by_day_reads_a_partial_first_day_from_the_findings_6248() -> None:
    db = _Db([])
    await ef.findings_by_day(cast(AsyncSession, db), ORG, since=EARLIER)
    counted, edge = (_sql(s) for s in db.statements)
    assert "FROM exposure_finding_counts" in counted
    assert "exposure_findings.first_seen_at >=" in edge and "exposure_findings.first_seen_at <" in edge
    assert "count(*) FILTER (WHERE exposure_findings.state !=" in edge
