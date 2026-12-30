# SPDX-License-Identifier: Apache-2.0

"""The counts beside a page of signals, of signal paths and of findings, on a real PostgreSQL (#7344).

Each is one grouped read or the counts kept on write. They equal a count of the rows themselves, with and without
filters, for an administrator and for a person who sees their own signals only.
"""

from __future__ import annotations

import importlib.util
import uuid
from collections import Counter
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import event, func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

import app.models  # noqa: F401 - registers every mapper on Base.metadata
from app.core import migrations
from app.models.ctem_case import CtemCase
from app.models.ctem_signal import CtemSignal
from app.models.exposure_finding import ExposureFinding
from app.models.organization import Organization
from app.services import exposure_finding_counts
from app.services import exposure_findings as ef
from app.services.ctem.signals import signal_filter_keys, signals
from tests.scratch_database import ALL_TABLES, ScratchDatabase, scratch_database

pytestmark = pytest.mark.integration

NOW = datetime.now(UTC)
SINCE = NOW - timedelta(days=30)
PATHS = ("new_vulnerability", "surface_drift", "new_exposure")
SOURCES = ("opencti", "shodan", "shodan+censys", "defender")
STATES = ("watchlist", "to_validate", "discarded", "case_opened", "confirmed")


@asynccontextmanager
async def _database() -> AsyncIterator[tuple[ScratchDatabase, uuid.UUID, AsyncSession]]:
    async with scratch_database("ctempagecounts7344", tables=ALL_TABLES, extensions=("vector",)) as db:
        async with db.engine.begin() as conn:
            await conn.run_sync(signal_filter_keys.install)
        async with db.engine.connect() as conn:
            await conn.run_sync(lambda sync_conn: exposure_finding_counts.rebuild(sync_conn.engine))
        async with db.sessions() as session:
            org = Organization(id=uuid.uuid4(), name="A", role="primary", relationship=None)
            session.add(org)
            await session.flush()
            await _seed(session, org.id)
            yield db, org.id, session


async def _seed(session: AsyncSession, org: uuid.UUID) -> None:
    cases = [
        CtemCase(
            organization_id=org,
            vertical="cyber",
            title=f"case {state}",
            remediation_kind="close_exposure",
            keys=[f"exposure:{state}"],
            state=state,
        )
        for state in ("resolved", "remediating")
    ]
    session.add_all(cases)
    await session.flush()
    for n in range(120):
        state = STATES[n % 5]
        evidence: dict[str, Any] = {}
        if n % 4 == 1:
            evidence = {signals.SOURCE_KEY_EVIDENCE: "opencti:listener"}
        elif n % 4 == 2:
            evidence = {signals.SOURCES_EVIDENCE: ["opencti:listener", "opencti:pir"]}
        session.add(
            CtemSignal(
                organization_id=org,
                trigger_path=PATHS[n % 3],
                lens="inside",
                source_provider=SOURCES[(n // 3) % 4],
                source_external_id=f"ext-{n}",
                subject_kind="host",
                subject_ref=f"host-{n}",
                subject_label=f"Host {n}",
                dedupe_key=f"key-{n}",
                state=state,
                case_id=cases[(n // 5) % 2].id if state == "case_opened" else None,
                evidence=evidence,
                first_seen_at=NOW - timedelta(days=60),
                observed_at=NOW,
                last_seen_at=NOW - timedelta(days=n % 45, minutes=n),
                recorded_via="listener",
                recorded_by="alice" if n % 7 == 0 else "system",
            )
        )
        session.add(
            ExposureFinding(
                organization_id=org,
                source_provider="defender" if n % 3 else "github",
                source_kind="sync",
                integration_id="int-1" if n % 2 else "int-2",
                asset_key=f"asset-{n}",
                finding_key=f"F-{n}",
                kind="vulnerability" if n % 4 else "code_flaw",
                severity="high",
                state="fixed" if n % 5 == 0 else "open",
                title=f"Finding {n}",
                main_value=f"F-{n}",
                identity_keys=[],
                asset_quality="stable",
                external_id=f"ext-{n}",
                first_seen_at=NOW - timedelta(days=n % 9),
                last_seen_at=NOW,
            )
        )
    await session.commit()


async def _rows(session: AsyncSession, reader: str | None) -> list[tuple[CtemSignal, str]]:
    """The signals the reader sees, each with the state it counts under."""
    closed = {c.id for c in (await session.execute(select(CtemCase))).scalars() if c.state == "resolved"}
    seen = (await session.execute(select(CtemSignal))).scalars()
    return [
        (row, signals.CASE_CLOSED_COUNT if row.case_id in closed else row.state)
        for row in seen
        if reader is None or row.recorded_by == reader
    ]


@pytest.mark.parametrize("reader", [None, "alice"], ids=["administrator", "own signals"])
async def test_the_paths_count_what_the_rows_say_in_one_statement(reader: str | None) -> None:
    async with _database() as (db, org, session):
        rows = await _rows(session, reader)
        ran: list[str] = []

        def record(_conn: Any, _cursor: Any, statement: str, *_rest: Any) -> None:
            ran.append(statement)

        event.listen(db.engine.sync_engine, "before_cursor_execute", record)
        try:
            seen = await signals.path_activity(session, organization_id=org, recorded_by=reader, since=SINCE)
        finally:
            event.remove(db.engine.sync_engine, "before_cursor_execute", record)
    assert len(ran) == 1
    assert rows
    by_state = Counter((row.trigger_path, state) for row, state in rows)
    assert {(p, s): n for p, states in seen.counts.items() for s, n in states.items() if n} == dict(by_state)
    for path in PATHS:
        mine = [row for row, _ in rows if row.trigger_path == path]
        assert seen.by_path[path]["count_30d"] == sum(row.last_seen_at >= SINCE for row in mine)
        assert seen.by_path[path]["last_signal_at"] == max(row.last_seen_at for row in mine).isoformat()
        expected: dict[str, list[datetime]] = {}
        for row in mine:
            own = row.evidence.get(signals.SOURCE_KEY_EVIDENCE) or row.source_provider
            for source in row.evidence.get(signals.SOURCES_EVIDENCE) or [own]:
                expected.setdefault(source, []).append(row.last_seen_at)
        assert seen.by_source[path] == {
            source: {"count_30d": sum(at >= SINCE for at in times), "last_signal_at": max(times).isoformat()}
            for source, times in expected.items()
        }


@pytest.mark.parametrize("reader", [None, "alice"], ids=["administrator", "own signals"])
@pytest.mark.parametrize("state", [None, "watchlist", "case_opened", signals.CASE_CLOSED_COUNT, "in_scope"])
@pytest.mark.parametrize("q", [None, "Host 1"])
async def test_a_facet_equals_the_total_of_the_list_it_opens(
    reader: str | None, state: str | None, q: str | None
) -> None:
    async with _database() as (_db, org, session):
        scope: dict[str, Any] = {"organization_id": org, "recorded_by": reader}

        async def total(**filters: Any) -> int:
            return (await signals.list_signals(session, limit=1, state=state, q=q, **scope, **filters))[1]

        for paths, sources in (
            (None, None),
            (["surface_drift"], None),
            (None, ["censys"]),
            (["new_exposure"], ["shodan"]),
        ):
            facets = await signals.signal_facets(
                session, state=state, q=q, trigger_path=paths, source_provider=sources, **scope
            )
            for path in PATHS:
                assert facets["trigger_path"].get(path, 0) == await total(trigger_path=[path], source_provider=sources)
            for source in ("opencti", "shodan", "censys", "defender"):
                assert facets["source"].get(source, 0) == await total(trigger_path=paths, source_provider=[source])
            # The state tabs ignore the search, the path and the source.
            assert facets["state"] == (await signals.list_signals(session, limit=1, **scope))[2]


FILTERS = [
    ef.FindingFilter(),
    ef.FindingFilter(states=()),
    ef.FindingFilter(states=("fixed",)),
    ef.FindingFilter(providers=("Defender",)),
    ef.FindingFilter(providers=("defender",), integration_ids=("INT-1",), states=()),
    ef.FindingFilter(providers=("github",), kinds=("code_flaw",)),
    ef.FindingFilter(providers=("absent",)),
    # Filters the kept counts do not hold: the findings are counted.
    ef.FindingFilter(providers=("defender",), severities=("high",)),
    ef.FindingFilter(providers=("defender",), query="F-1"),
    ef.FindingFilter(kinds=("vulnerability",), cve_code_flaws_as_vulnerabilities=True),
]


async def test_the_total_of_a_source_equals_a_count_of_its_findings_after_every_write() -> None:
    async with _database() as (_db, org, session):
        for change in (
            None,
            "UPDATE exposure_findings SET state = 'fixed' WHERE finding_key LIKE 'F-2%'",
            "UPDATE exposure_findings SET state = 'open' WHERE finding_key LIKE 'F-5%'",
            "UPDATE exposure_findings SET integration_id = 'int-1' WHERE finding_key LIKE 'F-4%'",
            "DELETE FROM exposure_findings WHERE finding_key LIKE 'F-3%'",
        ):
            if change:
                await session.execute(text(change))
                await session.commit()
            for flt in FILTERS:
                counted = select(func.count()).select_from(ExposureFinding).where(*ef.filter_clauses(org, flt))
                raw = (await session.execute(counted)).scalar()
                assert (await ef.list_source_findings(session, org, flt))["total"] == raw, (change, flt)


async def test_a_page_of_findings_names_its_cases_without_reading_every_signal() -> None:
    async with _database() as (db, org, session):
        await session.execute(
            text(
                "INSERT INTO ctem_signals (id, organization_id, trigger_path, lens, source_provider, source_external_id,"
                " subject_kind, subject_ref, observed_at, first_seen_at, last_seen_at, seen_count, evidence, dedupe_key,"
                " state, recorded_via, recorded_by, created_at, updated_at)"
                " SELECT gen_random_uuid(), :org, 'new_vulnerability', 'inside', 'defender', 'other-' || n, 'host',"
                " 'other-' || n, now(), now(), now(), 1, '{}', 'other-' || n, 'watchlist', 'listener', 'system', now(),"
                " now() FROM generate_series(1, 20000) AS n"
            ),
            {"org": org},
        )
        await session.commit()
        await session.execute(text("ANALYZE ctem_signals"))
        await session.commit()
        findings = [
            {"id": f"f-{n}", "source_provider": SOURCES[(n // 3) % 4], "external_id": f"ext-{n}"} for n in range(120)
        ]
        ran: list[tuple[str, Any]] = []

        def record(_conn: Any, _cursor: Any, statement: str, parameters: Any, *_rest: Any) -> None:
            ran.append((statement, parameters))

        event.listen(db.engine.sync_engine, "before_cursor_execute", record)
        try:
            named = await ef.cases_of_findings(session, org, findings)
            backed = await ef.case_backed(session, org, findings)
        finally:
            event.remove(db.engine.sync_engine, "before_cursor_execute", record)
        assert set(named) == backed == {f"f-{n}" for n in range(120) if STATES[n % 5] == "case_opened"}
        raw: Any = (await (await session.connection()).get_raw_connection()).driver_connection
        assert len(ran) == 2
        for statement, parameters in ran:
            plan = "\n".join(r[0] for r in await raw.fetch(f"EXPLAIN {statement}", *parameters))
            # With a handful of cases the planner may start from them instead: their signals alone are read then.
            assert "ix_ctem_signals_case_external" in plan or "ix_ctem_signals_org_case" in plan, plan
            assert "Seq Scan on ctem_signals" not in plan, plan
        assert "ix_ctem_signals_case_external" in plan, plan


async def test_the_revision_builds_and_drops_the_index_the_model_declares() -> None:
    path = (
        Path(migrations.__file__).parents[2]
        / "alembic"
        / "versions"
        / "s7344caseext1_ctem_signals_case_external_index.py"
    )
    spec = importlib.util.spec_from_file_location("s7344caseext1", path)
    assert spec is not None and spec.loader is not None
    revision = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(revision)
    async with _database() as (db, _org, session):
        await session.commit()

        async def run(step: Any) -> str | None:
            def call(sync_conn: Any) -> None:
                context = MigrationContext.configure(sync_conn)
                with Operations.context(context), context.begin_transaction():
                    step()

            async with db.engine.connect() as conn:
                await conn.run_sync(call)
            async with db.engine.connect() as conn:
                found = text("SELECT indexdef FROM pg_indexes WHERE indexname = 'ix_ctem_signals_case_external'")
                return (await conn.execute(found)).scalar()

        async with db.engine.connect() as conn:
            found = text("SELECT indexdef FROM pg_indexes WHERE indexname = 'ix_ctem_signals_case_external'")
            declared = (await conn.execute(found)).scalar()
        assert declared is not None
        assert await run(revision.downgrade) is None
        assert await run(revision.upgrade) == declared
        assert await run(revision.upgrade) == declared
