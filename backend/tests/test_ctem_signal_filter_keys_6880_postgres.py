# SPDX-License-Identifier: Apache-2.0

"""#6880 on PostgreSQL: the reason code and CVE filters of the signals never load the decision or evidence records.

The two keys are derived by a trigger, so they follow every write; a row written before the trigger is answered from
its records until it is filled. The blocks read are measured on the statements the service really runs.
"""

from __future__ import annotations

import importlib.util
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import Table, event, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

import app.models  # noqa: F401 - registers every mapper on Base.metadata
from app.core import migrations
from app.models.ctem_signal import CtemSignal
from app.models.organization import Organization
from app.services.ctem.signals import signal_filter_keys as keys
from app.services.ctem.signals import signals
from tests.scratch_database import ScratchDatabase, scratch_database, with_referenced_tables

pytestmark = pytest.mark.integration

T0 = datetime(2026, 12, 20, 6, 0, tzinfo=UTC)
CVE = "CVE-2021-44228"
#: What each signal names, by its subject: the texts the ``cve`` filter reads.
NAMED: dict[str, dict[str, Any]] = {
    "ref cve-2021-44228": {},
    "label": {"subject_label": "Log4Shell (Cve-2021-44228)"},
    "listed": {"evidence": {"cves": ["CVE-2021-45046", CVE]}},
    # The three ``signal_cve_ids`` leaves out: an advisory's CVE, a free text, a display label.
    "advisory": {"evidence": {"cve_id": CVE}},
    "free text": {"evidence": {"note": f"seen with {CVE}, patched since"}},
    "display label": {"subject_label": f"{CVE} on host", "evidence": {"display_label": True}},
}
OTHERS: dict[str, dict[str, Any]] = {
    "longer id": {"evidence": {"cves": ["CVE-2021-442281"]}},
    "longer id cve-2021-442289": {},
    "shorter id": {"evidence": {"cve": "CVE-2021-4422"}},
    "no cve": {"evidence": {"note": "nothing"}},
}


@asynccontextmanager
async def _database(*, trigger: bool) -> AsyncIterator[ScratchDatabase]:
    tables = with_referenced_tables([cast(Table, CtemSignal.__table__)])
    async with scratch_database("ctemkeys", tables=tables) as db:
        if trigger:
            async with db.engine.begin() as conn:
                await conn.run_sync(keys.install)
        yield db


async def _organization(session: AsyncSession) -> uuid.UUID:
    org = Organization(id=uuid.uuid4(), name="A", role="primary", relationship=None)
    session.add(org)
    await session.flush()
    return org.id


def _signal(org: uuid.UUID, ref: str, **fields: Any) -> CtemSignal:
    return CtemSignal(
        organization_id=org,
        subject_ref=ref,
        dedupe_key=ref,
        updated_at=T0,
        **{
            "trigger_path": "new_vulnerability",
            "lens": "world",
            "source_provider": "opencti",
            "subject_kind": "vulnerability",
            "recorded_via": "listener",
            "recorded_by": "system",
            "evidence": {},
            **fields,
        },
    )


async def _listed(session: AsyncSession, org: uuid.UUID, **filters: Any) -> set[str]:
    rows, total, counts = await signals.list_signals(session, organization_id=org, recorded_by=None, **filters)
    counted, _ = await signals.count_signals(
        session, organization_id=org, recorded_by=None, group_by=["state"], **filters
    )
    assert total == counted == sum(counts.values()) == len(rows)
    return {row.subject_ref for row in rows}


async def _by_reason(session: AsyncSession, org: uuid.UUID) -> dict[Any, int]:
    _, rows = await signals.count_signals(session, organization_id=org, recorded_by=None, group_by=["reason_code"])
    return {row["reason_code"]: row["count"] for row in rows}


@pytest.mark.parametrize("trigger", [False, True], ids=["not filled", "filled"])
async def test_the_filters_answer_the_same_for_a_filled_row_and_one_not_filled_yet(trigger: bool) -> None:
    async with _database(trigger=trigger) as db, db.sessions() as session:
        org = await _organization(session)
        session.add_all(_signal(org, ref, **fields) for ref, fields in {**NAMED, **OTHERS}.items())
        session.add(_signal(org, "decided", decision={"reason_code": "asset_not_seen"}))
        await session.commit()
        unfilled = select(CtemSignal.id).where(CtemSignal.named_cves.is_(None))
        assert (len((await session.execute(unfilled)).all()) == 0) is trigger

        assert await _listed(session, org, cve=CVE.lower()) == set(NAMED)
        assert await _listed(session, org, cve="CVE-2021-4422") == {"shorter id"}
        assert await _listed(session, org, cve="CVE-2099-0001") == set()
        assert await _listed(session, org, reason_code="asset_not_seen") == {"decided"}
        assert await _listed(session, org, reason_code="unknown_code") == set()
        assert await _by_reason(session, org) == {None: len(NAMED) + len(OTHERS), "asset_not_seen": 1}


async def test_the_keys_follow_every_change_of_the_evidence_and_the_decision() -> None:
    async with _database(trigger=True) as db, db.sessions() as session:
        org = await _organization(session)
        row = _signal(org, "one", evidence={"cve": CVE}, decision={"reason_code": "score_missing"})
        session.add(row)
        await session.commit()

        row.decision = {"reason_code": "asset_not_seen"}
        row.evidence = {"cve": "CVE-2021-45046"}
        await session.commit()
        assert await _listed(session, org, reason_code="score_missing") == set()
        assert await _listed(session, org, reason_code="asset_not_seen") == {"one"}
        assert await _listed(session, org, cve=CVE) == set()
        assert await _listed(session, org, cve="CVE-2021-45046") == {"one"}

        # A writer that sets the keys itself, or goes around the ORM, cannot make them disagree.
        await session.execute(update(CtemSignal).values(reason_code="wrong", named_cves=["CVE-2000-0001"]))
        await session.execute(text("UPDATE ctem_signals SET decision = NULL"))
        await session.commit()
        assert await _by_reason(session, org) == {None: 1}
        assert await _listed(session, org, cve="CVE-2021-45046") == {"one"}


async def test_a_record_postgresql_cannot_parse_never_stops_a_write() -> None:
    async with _database(trigger=True) as db, db.sessions() as session:
        org = await _organization(session)
        session.add(_signal(org, "one", evidence={"cve": CVE}))
        # The index of the score recheck refuses such a record on its own, but not on a signal that opened a case.
        await session.execute(text("DROP INDEX ix_ctem_signals_score_recheck"))
        await session.commit()
        stored = text("UPDATE ctem_signals SET decision = CAST(:record AS json)")
        await session.execute(stored, {"record": '{"reason_code": "x", "note": "\\u0000"}'})
        too_long = {"note": "CVE-2021-" + "9" * 5000}
        session.add(_signal(org, "two", evidence=too_long))
        await session.commit()
        assert await _by_reason(session, org) == {None: 2}
        assert await _listed(session, org, cve=CVE) == {"one"}
        assert await _listed(session, org, cve="CVE-2021-" + "9" * 19) == set()


#: What the evidence of each signal says of its sources (#6303).
SOURCES: dict[str, dict[str, Any]] = {
    "several": {"xtm_sources": ["opencti:listener", "opencti:pir"], "xtm_source_key": "other"},
    "one": {"xtm_source_key": "opencti:listener"},
    "none": {"note": "nothing"},
}
#: The signals each source counts.
BY_SOURCE = {"opencti:listener": 2, "opencti:pir": 1, "opencti": 1}


async def _by_source(session: AsyncSession, org: uuid.UUID) -> dict[str, int]:
    since = datetime.now(UTC) - timedelta(days=30)
    found = await signals.activity_by_source(session, organization_id=org, recorded_by=None, since=since)
    return {source: row["count_30d"] for source, row in found["new_vulnerability"].items()}


@pytest.mark.parametrize("trigger", [False, True], ids=["not filled", "filled"])
async def test_the_activity_per_source_is_the_same_for_a_filled_row_and_one_not_filled_yet(trigger: bool) -> None:
    async with _database(trigger=trigger) as db, db.sessions() as session:
        org = await _organization(session)
        session.add_all(_signal(org, ref, evidence=evidence) for ref, evidence in SOURCES.items())
        await session.commit()
        unfilled = select(CtemSignal.id).where(CtemSignal.source_keys.is_(None))
        assert (len((await session.execute(unfilled)).all()) == 0) is trigger
        assert await _by_source(session, org) == BY_SOURCE
        if trigger:
            # The provider of a signal whose evidence names no source, changed by a writer of its own.
            await session.execute(text("UPDATE ctem_signals SET source_provider = 'wiz' WHERE subject_ref = 'none'"))
            await session.commit()
            assert await _by_source(session, org) == {"opencti:listener": 2, "opencti:pir": 1, "wiz": 1}


def _revision(name: str = "r6880sigkeys1_ctem_signal_filter_keys") -> Any:
    path = Path(migrations.__file__).parents[2] / "alembic" / "versions" / f"{name}.py"
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


async def _run(db: ScratchDatabase, step: Any) -> None:
    def call(sync_conn: Any) -> None:
        context = MigrationContext.configure(sync_conn)
        with Operations.context(context), context.begin_transaction():
            step()

    async with db.engine.connect() as conn:
        await conn.run_sync(call)


_INDEXES = (
    "SELECT indexname, indexdef FROM pg_indexes WHERE tablename = 'ctem_signals'"
    " AND (indexdef LIKE '%named_cves%' OR indexname = 'ix_ctem_signals_org_reason') ORDER BY indexname"
)


async def test_the_revision_adds_the_keys_then_the_fill_reaches_every_row() -> None:
    revision = _revision()
    async with _database(trigger=False) as db:
        async with db.sessions() as session:
            org = await _organization(session)
            session.add_all(
                _signal(org, ref, decision={"reason_code": "asset_not_seen"}, **fields) for ref, fields in NAMED.items()
            )
            await session.commit()
            declared = [tuple(r) for r in (await session.execute(text(_INDEXES))).all()]
        assert len(declared) == 3

        await _run(db, revision.downgrade)
        async with db.engine.connect() as conn:
            assert (await conn.execute(text(_INDEXES))).all() == []
        for _ in range(2):  # A second run changes nothing.
            await _run(db, revision.upgrade)
        async with db.sessions() as session:
            # The migration builds the indexes the model declares, and writes no row.
            assert [tuple(r) for r in (await session.execute(text(_INDEXES))).all()] == declared
            unfilled = text("SELECT count(*) FROM ctem_signals WHERE named_cves IS NULL")
            assert (await session.execute(unfilled)).scalar() == len(NAMED)
            # Half way through the fill: a signal written since is found with those not filled yet.
            session.add(_signal(org, "new", evidence={"cve": CVE}, decision={"reason_code": "asset_not_seen"}))
            await session.commit()
            assert await _listed(session, org, cve=CVE) == {*NAMED, "new"}
            assert await _listed(session, org, reason_code="asset_not_seen") == {*NAMED, "new"}
            assert await _by_reason(session, org) == {"asset_not_seen": len(NAMED) + 1}

            assert await keys.fill(session, batch=4) == len(NAMED)
            assert (await session.execute(unfilled)).scalar() == 0
            assert await _listed(session, org, cve=CVE) == {*NAMED, "new"}
            assert await _listed(session, org, reason_code="asset_not_seen") == {*NAMED, "new"}
            # The fill is no sighting and no decision: the clocks the rechecks select on do not move.
            assert set((await session.execute(select(CtemSignal.updated_at))).scalars()) == {T0}
        assert await keys.run_upgrade_repair() == 0

        await _run(db, revision.downgrade)
        async with db.engine.connect() as conn:
            assert (await conn.execute(text(_INDEXES))).all() == []
            assert not await conn.run_sync(keys.trigger_present)


async def test_the_source_keys_reach_a_table_whose_other_keys_are_filled() -> None:
    revision = _revision("s6303sigsrc01_ctem_signal_source_keys")
    column = text(
        "SELECT count(*) FROM information_schema.columns WHERE table_name = 'ctem_signals'"
        " AND column_name = 'source_keys' AND table_schema = ANY(current_schemas(false))"
    )
    async with _database(trigger=False) as db:
        async with db.sessions() as session:
            org = await _organization(session)
            session.add_all(_signal(org, ref, evidence=evidence) for ref, evidence in SOURCES.items())
            await session.commit()
            # As #6880 left them: filled, by a trigger that knew nothing of the sources.
            await session.execute(text("UPDATE ctem_signals SET named_cves = '{}'"))
            await session.commit()
        await _run(db, revision.downgrade)
        async with db.engine.connect() as conn:
            assert (await conn.execute(column)).scalar() == 0
            assert not await conn.run_sync(keys.trigger_present)
        for _ in range(2):  # A second run changes nothing.
            await _run(db, revision.upgrade)
        async with db.sessions() as session:
            assert await _by_source(session, org) == BY_SOURCE
            assert await keys.fill(session, batch=2) == len(SOURCES)
            assert await keys.fill(session) == 0
            assert await _by_source(session, org) == BY_SOURCE
            assert set((await session.execute(select(CtemSignal.updated_at))).scalars()) == {T0}


async def test_an_older_revision_installs_the_trigger_before_the_newer_column_exists() -> None:
    """An install older than #6880 runs both revisions: a signal written between the two is not refused."""
    async with _database(trigger=False) as db:
        await _run(db, _revision("s6303sigsrc01_ctem_signal_source_keys").downgrade)
        await _run(db, _revision().downgrade)
        await _run(db, _revision().upgrade)
        async with db.sessions() as session:
            org = await _organization(session)
            session.add(_signal(org, "between", evidence={"cve": CVE}))
            await session.commit()
            assert await _listed(session, org, cve=CVE) == {"between"}


async def test_without_the_trigger_the_fill_writes_nothing() -> None:
    async with _database(trigger=False) as db, db.sessions() as session:
        org = await _organization(session)
        session.add(_signal(org, "one", evidence={"cve": CVE}))
        await session.commit()
        assert await keys.fill(session) == 0
        assert await _listed(session, org, cve=CVE) == {"one"}


async def test_a_fresh_install_gets_the_trigger_at_startup(monkeypatch: pytest.MonkeyPatch) -> None:
    async with _database(trigger=False) as db:
        monkeypatch.setattr(migrations, "engine", db.engine)
        for _ in range(2):
            await migrations._ensure_ctem_signal_filter_keys()
            async with db.engine.connect() as conn:
                assert await conn.run_sync(keys.trigger_present)


ROWS = 30_000
RARE = 158
#: The table without its records is about 1,100 blocks here; loading one record of every row reads over 60,000.
MAX_BLOCKS = 4_000
_SEED = text(
    "INSERT INTO ctem_signals (id, organization_id, trigger_path, lens, source_provider, subject_kind, subject_ref,"
    " observed_at, first_seen_at, last_seen_at, seen_count, evidence, dedupe_key, state, decision, recorded_via,"
    " recorded_by, created_at, updated_at)"
    " SELECT gen_random_uuid(), CAST(:org AS uuid), 'new_vulnerability', 'world', 'opencti', 'vulnerability',"
    " 'subject-' || n, now(), now(), now() - n * interval '1 second', 1,"
    " json_build_object('pad', CAST(:pad AS text), 'note', 'CVE-2024-' || (10000 + n)), 'key-' || n, 'discarded',"
    " CASE WHEN n > 25000 THEN NULL ELSE json_build_object('pad', CAST(:pad AS text), 'reason_code',"
    " CASE WHEN n <= CAST(:rare AS integer) THEN 'rare' WHEN n <= 20000 THEN 'common' ELSE 'other' END) END,"
    " 'listener', 'system', now(), now()"
    " FROM generate_series(1, CAST(:rows AS integer)) AS n"
)


async def _blocks(db: ScratchDatabase, session: AsyncSession, call: Any) -> tuple[Any, int]:
    """What *call* answers and the most blocks one of its statements reads (EXPLAIN on the statements it ran)."""
    ran: list[tuple[str, Any]] = []

    def record(_conn: Any, _cursor: Any, statement: str, parameters: Any, _context: Any, _many: bool) -> None:
        ran.append((statement, parameters))

    event.listen(db.engine.sync_engine, "before_cursor_execute", record)
    try:
        answer = await call(session)
    finally:
        event.remove(db.engine.sync_engine, "before_cursor_execute", record)
    assert ran
    raw: Any = (await (await session.connection()).get_raw_connection()).driver_connection
    worst = 0
    for statement, parameters in ran:
        if not statement.lstrip().upper().startswith(("SELECT", "WITH")):
            continue  # A savepoint has no plan.
        plan = await raw.fetchval(f"EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) {statement}", *parameters)
        root = plan[0]["Plan"]
        worst = max(worst, root["Shared Hit Blocks"] + root["Shared Read Blocks"])
    return answer, worst


async def test_no_filter_reads_the_records_of_a_large_table() -> None:
    async with _database(trigger=True) as db, db.sessions() as session:
        org = await _organization(session)
        pad = "".join(uuid.uuid4().hex for _ in range(250))
        await session.execute(_SEED, {"org": org, "pad": pad, "rare": RARE, "rows": ROWS})
        await session.commit()
        await session.execute(text("ANALYZE ctem_signals"))
        await session.commit()

        scope: dict[str, Any] = {"organization_id": org, "recorded_by": None}
        found = {"rare": RARE, "common": 20_000 - RARE, "absent": 0}
        for filters, expected in [
            *(({"reason_code": code}, number) for code, number in found.items()),
            ({"cve": "CVE-2024-12345"}, 1),
            ({"cve": "CVE-2024-1234"}, 0),
        ]:
            (_, total, _), blocks = await _blocks(
                db, session, lambda s, f=filters: signals.list_signals(s, limit=1, **scope, **f)
            )
            assert total == expected
            assert blocks < MAX_BLOCKS, f"list {filters}: {blocks} blocks"
            (total, _), blocks = await _blocks(
                db, session, lambda s, f=filters: signals.count_signals(s, group_by=["state"], **scope, **f)
            )
            assert total == expected
            assert blocks < MAX_BLOCKS, f"count {filters}: {blocks} blocks"

        (total, rows), blocks = await _blocks(
            db, session, lambda s: signals.count_signals(s, group_by=["state", "reason_code"], **scope)
        )
        assert total == ROWS
        assert {row["reason_code"]: row["count"] for row in rows} == {
            "rare": RARE,
            "common": 20_000 - RARE,
            "other": 5_000,
            None: 5_000,
        }
        assert blocks < MAX_BLOCKS, f"by reason code: {blocks} blocks"

        # #6303: the activity per source, read by every CTEM screen.
        since = datetime.now(UTC) - timedelta(days=30)
        by_source, blocks = await _blocks(db, session, lambda s: signals.activity_by_source(s, since=since, **scope))
        assert by_source["new_vulnerability"]["opencti"]["count_30d"] == ROWS
        assert blocks < MAX_BLOCKS, f"by source: {blocks} blocks"
