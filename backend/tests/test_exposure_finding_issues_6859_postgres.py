"""#6859 on PostgreSQL: how findings keep, move, close and rebuild the source issues behind them."""

from __future__ import annotations

import importlib.util
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy.dialects.postgresql import asyncpg

import app.models  # noqa: F401 - registers every mapper on Base.metadata
from app.core.database import Base
from app.models.ctem_signal import CtemSignal
from app.models.exposure_finding import ExposureFinding as F
from app.models.organization import Organization
from app.services import exposure_finding_issue_repair as repair
from app.services import exposure_finding_issues
from app.services import exposure_findings as ef
from app.services.ctem.cases import case_asset_table as ctem_case_asset_table
from app.services.ctem.risks.accepted_risk_fixed import source_states
from tests.scratch_database import ScratchDatabase, scratch_database

pytestmark = pytest.mark.integration

ORG = uuid.uuid4()
NOW = datetime(2026, 12, 27, 12, tzinfo=UTC)
OLD = NOW - timedelta(days=40)
REPO = "acme/shop"
CVE = "CVE-2026-1000"


@pytest.fixture
async def db() -> AsyncIterator[ScratchDatabase]:
    names = ("exposure_findings", "ctem_signals", "ctem_cases", "organization_assets", "organization_asset_sources")
    async with scratch_database("findings6859", tables=[Base.metadata.tables[t] for t in names]) as scratch:
        async with scratch.sessions() as session:
            session.add(Organization(id=ORG, name="A", role="primary", relationship=None))
            await session.commit()
        yield scratch


def _finding(issue: str, key: str, severity: str = "low", **facts: Any) -> ef.FindingRow:
    return ef.FindingRow(
        REPO, key, "code_flaw", external_id=issue, severity=severity, trigger_path="code_flaw", **facts
    )


async def _record(
    db: ScratchDatabase, *rows: ef.FindingRow, whole: bool = False, now: datetime = NOW, kind: str = "listener"
) -> ef.RecordResult:
    async with db.sessions() as session:
        done = await ef.record(
            session,
            organization_id=ORG,
            provider="aikido",
            source_kind=kind,
            integration_id="i-1",
            rows={REPO: list(rows)},
            close_gone=whole,
            now=now,
        )
        assert not done.errors, done.error
        await session.commit()
        return done


async def _close(db: ScratchDatabase, *ids: str) -> int:
    async with db.sessions() as session:
        done = await ef.mark_fixed_at_source(session, organization_id=ORG, provider="aikido", external_ids=ids)
        await session.commit()
        return done


async def _stored(db: ScratchDatabase) -> dict[str, F]:
    async with db.sessions() as session:
        return {row.finding_key: row for row in (await session.execute(sa.select(F))).scalars()}


async def test_a_delivery_adds_its_issue_and_a_whole_read_replaces_them(db: ScratchDatabase) -> None:
    await _record(db, _finding("1", CVE, "high", installed_version="1.0"))
    await _record(db, _finding("2", CVE, "low", installed_version="2.0"))
    await _record(db, _finding("2", CVE, "low", installed_version="2.0"))
    row = (await _stored(db))[CVE]
    assert (row.external_id, row.severity, row.installed_version) == ("1", "high", "1.0")
    assert row.other_issues == {"2": {"severity": "low", "installed_version": "2.0"}}

    await _record(db, _finding("2", CVE, "low", installed_version="2.1"), whole=True)
    row = (await _stored(db))[CVE]
    assert (row.external_id, row.severity, row.installed_version, row.other_issues) == ("2", "low", "2.1", None)


async def test_a_finding_is_fixed_with_its_last_issue(db: ScratchDatabase) -> None:
    await _record(db, _finding("1", CVE, "high"))
    await _record(db, _finding("2", CVE, "low"))
    assert await _close(db, "1") == 0
    row = (await _stored(db))[CVE]
    assert (row.state, row.severity, row.external_id, row.other_issues) == ("open", "low", "2", None)
    assert await _close(db, "2") == 1
    assert (await _stored(db))[CVE].state == "fixed"

    # Reported again, it opens on that issue alone: the other one stays closed.
    await _record(db, _finding("1", CVE, "high"))
    row = (await _stored(db))[CVE]
    assert (row.state, row.external_id, row.other_issues) == ("open", "1", None)

    await _record(db, _finding("3", CVE, "low"))
    assert await _close(db, "1", "3") == 1


async def test_an_advisory_that_gets_its_cve_moves_its_finding(db: ScratchDatabase) -> None:
    await _record(db, _finding("1", "code:AIKIDO-1/lodash", "high"), now=OLD)
    before = (await _stored(db))["code:AIKIDO-1/lodash"]
    await _record(db, _finding("1", CVE, "high"))
    stored = await _stored(db)
    assert set(stored) == {CVE}
    assert (stored[CVE].id, stored[CVE].first_seen_at, stored[CVE].state) == (before.id, OLD, "open")


async def test_an_issue_joining_a_known_cve_brings_its_first_sighting(db: ScratchDatabase) -> None:
    await _record(db, _finding("1", "code:AIKIDO-1/lodash", "high"), now=OLD)
    await _record(db, _finding("2", CVE, "low"), now=NOW - timedelta(days=1))
    await _record(db, _finding("1", CVE, "high"))
    stored = await _stored(db)
    assert set(stored) == {CVE}
    assert (stored[CVE].first_seen_at, stored[CVE].external_id, list(stored[CVE].other_issues or {})) == (
        OLD,
        "1",
        ["2"],
    )


async def test_an_issue_leaves_the_finding_it_shared(db: ScratchDatabase) -> None:
    await _record(db, _finding("1", CVE, "high"), _finding("2", CVE, "low"), whole=True)
    await _record(db, _finding("1", "CVE-2026-1001", "high"))
    stored = await _stored(db)
    assert (stored[CVE].external_id, stored[CVE].severity, stored[CVE].other_issues) == ("2", "low", None)
    assert stored["CVE-2026-1001"].external_id == "1"


async def test_the_first_whole_read_after_the_new_keys_fixes_nothing(db: ScratchDatabase) -> None:
    async with db.sessions() as session:
        session.add(
            F(
                organization_id=ORG,
                source_provider="aikido",
                source_kind="sync",
                integration_id="i-1",
                asset_key=REPO,
                finding_key="code:lodash",
                kind="code_flaw",
                severity="low",
                external_id="2",
                first_seen_at=OLD,
                last_seen_at=OLD,
            )
        )
        await session.commit()
    read = (_finding("1", "code:AIKIDO-1/lodash", "high"), _finding("2", "code:AIKIDO-2/lodash", "low"))
    assert (await _record(db, *read, whole=True, kind="sync")).fixed == 0
    stored = await _stored(db)
    assert set(stored) == {"code:AIKIDO-1/lodash", "code:AIKIDO-2/lodash"}
    assert stored["code:AIKIDO-2/lodash"].first_seen_at == OLD
    assert {row.state for row in stored.values()} == {"open"}

    # A read that no longer lists one of the two fixes that one only.
    assert (await _record(db, read[0], whole=True, kind="sync")).fixed == 1
    assert {k: r.state for k, r in (await _stored(db)).items()} == {
        "code:AIKIDO-1/lodash": "open",
        "code:AIKIDO-2/lodash": "fixed",
    }


def _signal(issue: str, severity: str, **values: Any) -> CtemSignal:
    evidence = {
        "assets": [REPO, "7"],
        "affected_package": "lodash",
        "cve_id": f"AIKIDO-2026-{issue}",
        "severity": severity,
        "xtm_integration_id": "i-1",
    }
    defaults: dict[str, Any] = {
        "organization_id": ORG,
        "trigger_path": "code_flaw",
        "lens": "inside",
        "source_provider": "aikido",
        "source_external_id": issue,
        "subject_kind": "code",
        "subject_ref": "lodash",
        "dedupe_key": f"aikido:{issue}",
        "recorded_via": "listener",
        "recorded_by": "system",
        "first_seen_at": OLD,
        "last_seen_at": NOW - timedelta(days=int(issue)),
        "evidence": evidence,
    }
    return CtemSignal(**{**defaults, **values})


async def test_the_overwritten_findings_come_back_from_the_signals(
    db: ScratchDatabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(repair, "BATCH", 2)
    await _record(db, _finding("6", "code:lodash", "low", description="kept"), now=NOW - timedelta(days=6))
    async with db.sessions() as session:
        session.add_all(_signal(str(n), "high" if n < 3 else "low") for n in range(1, 7))
        session.add(_signal("7", "high", decision={"closed_at_source": NOW.isoformat()}))
        # Its evidence names no asset and its subject is not one: never a finding on a package name or a CVE.
        session.add(_signal("8", "high", subject_kind="vulnerability", subject_ref=CVE, evidence={"severity": "high"}))
        await session.commit()

    totals = await repair.rebuild(db.sessions)
    assert totals == {"signals": 8, "rebuilt": 5, "rekeyed": 1, "no_asset": 1}
    stored = await _stored(db)
    assert {k: (r.external_id, r.severity) for k, r in stored.items()} == {
        f"code:AIKIDO-2026-{n}/lodash": (str(n), "high" if n < 3 else "low") for n in range(1, 7)
    }
    assert {r.first_seen_at for r in stored.values()} == {OLD}
    assert stored["code:AIKIDO-2026-6/lodash"].description == "kept"
    assert stored["code:AIKIDO-2026-1/lodash"].last_seen_at == NOW - timedelta(days=1)

    again = await repair.rebuild(db.sessions)
    assert (again["rebuilt"], again["rekeyed"]) == (0, 0)
    assert {k: r.updated_at for k, r in (await _stored(db)).items()} == {k: r.updated_at for k, r in stored.items()}


async def test_a_fixed_finding_is_renamed_never_reopened(db: ScratchDatabase) -> None:
    await _record(db, _finding("1", "code:lodash"))
    await _close(db, "1")
    async with db.sessions() as session:
        session.add(_signal("1", "low"))
        await session.commit()
    await repair.rebuild(db.sessions)
    assert {k: r.state for k, r in (await _stored(db)).items()} == {"code:AIKIDO-2026-1/lodash": "fixed"}


async def test_the_rebuild_writes_nothing_for_a_signal_that_names_no_asset(db: ScratchDatabase) -> None:
    """#6863: an address, an account, a CVE or an advisory seen in OpenCTI is a signal, whatever is stored on its ref."""
    subjects = [
        ("identity", "credential_leak", "actor@mail.example"),
        ("identity", "credential_leak", "jdoe"),
        ("vulnerability", "new_vulnerability", CVE),
        ("vulnerability", "new_vulnerability", "GHSA-2222-3333-4444"),
    ]
    async with db.sessions() as session:
        for number, (kind, path, ref) in enumerate(subjects):
            # A row an older build stored on the ref for another object, so the rebuild has a neighbour to join.
            fields = {"external_id": f"old--{number}", "ref": ref, "label": ref, "evidence": {"event": "create"}}
            row = ef.from_signal_fields(fields, asset_key=ref, trigger_path=path)
            assert row is not None
            done = await ef.record(
                session,
                organization_id=ORG,
                provider="opencti",
                source_kind="listener",
                integration_id="cti",
                rows={ref: [row]},
                close_gone=False,
            )
            assert done.written == 1
            session.add(
                _signal(
                    str(number + 1),
                    "high",
                    source_provider="opencti",
                    source_external_id=f"new--{number}",
                    dedupe_key=f"opencti:{number}",
                    subject_kind=kind,
                    subject_ref=ref,
                    trigger_path=path,
                    evidence={"event": "create"},
                )
            )
        await session.commit()
        before = set((await session.execute(sa.select(F.id, F.finding_key, F.external_id))).all())
    totals = await repair.rebuild(db.sessions)
    assert totals == {"signals": 4, "rebuilt": 0, "rekeyed": 0, "no_asset": 4}
    async with db.sessions() as session:
        assert set((await session.execute(sa.select(F.id, F.finding_key, F.external_id))).all()) == before


async def test_a_source_read_whole_is_left_to_its_next_read(db: ScratchDatabase) -> None:
    await _record(db, _finding("1", "code:lodash"), whole=True, kind="sync")
    async with db.sessions() as session:
        session.add_all([_signal("1", "low"), _signal("2", "high")])
        await session.commit()
    await repair.rebuild(db.sessions)
    assert set(await _stored(db)) == {"code:lodash"}


async def test_the_rebuild_never_reads_a_whole_read_source_per_signal(
    db: ScratchDatabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Reopened: asked per signal whether its source delivers, one batch read every Defender finding 5,184 times."""
    # On 190,000 signals and 320,000 findings PostgreSQL walks the signals one by one by itself. On the volume a test
    # holds it does with a small batch, some delivered findings and no other join allowed (below).
    monkeypatch.setattr(repair, "BATCH", 5)
    findings, signals = 20_000, 2_000
    await _record(db, _finding("6", "code:lodash", "low"))
    async with db.engine.begin() as conn:
        await conn.execute(
            sa.text(
                "INSERT INTO exposure_findings (id, organization_id, source_provider, source_kind, integration_id,"
                " asset_key, finding_key, kind, state, identity_keys, asset_quality, external_id,"
                " first_seen_at, last_seen_at, created_at, updated_at)"
                " SELECT gen_random_uuid(), :org, CASE WHEN n % 40 = 0 THEN 'opencti' ELSE 'defender' END,"
                " CASE WHEN n % 40 = 0 THEN 'listener' ELSE 'sync' END, 'd', 'dev-' || n % 100, 'CVE-2026-' || (10000 + n),"
                " 'vulnerability', 'open', '[]', 'weak', 'd:' || n, :now, :now, :now, :now"
                " FROM generate_series(1, CAST(:rows AS int)) AS n"
            ),
            {"org": ORG, "now": NOW, "rows": findings},
        )
        await conn.execute(
            sa.text(
                "INSERT INTO ctem_signals (id, organization_id, trigger_path, lens, source_provider, source_external_id,"
                " subject_kind, subject_ref, dedupe_key, state, recorded_via, recorded_by, evidence, seen_count,"
                " observed_at, first_seen_at, last_seen_at, created_at, updated_at)"
                " SELECT gen_random_uuid(), :org, 'new_vulnerability', 'inside', 'defender', 'd:' || n, 'asset',"
                " 'dev-' || n % 100, 'defender:' || n, 'watchlist', 'listener', 'system', '{}', 1, :now, :now, :now, :now, :now"
                " FROM generate_series(1, CAST(:rows AS int)) AS n"
            ),
            {"org": ORG, "now": NOW, "rows": signals},
        )
    async with db.sessions() as session:
        session.add_all([_signal("1", "high"), _signal("6", "low")])
        await session.commit()
    async with db.engine.connect() as conn:
        autocommit = await conn.execution_options(isolation_level="AUTOCOMMIT")
        for table in ("exposure_findings", "ctem_signals"):
            await autocommit.execute(sa.text(f"ANALYZE {table}"))

    rows_read: list[int] = []

    @asynccontextmanager
    async def counted() -> AsyncIterator[Any]:
        async with db.sessions() as session:
            commit = session.commit

            async def _count() -> None:
                fetched = sa.text(
                    "SELECT seq_tup_read + idx_tup_fetch FROM pg_stat_xact_user_tables WHERE relname = 'exposure_findings'"
                )
                rows_read.append(int(await session.scalar(fetched) or 0))

            async def _commit() -> None:
                await _count()
                await commit()

            session.commit = _commit
            for plan in ("hashjoin", "mergejoin", "material", "memoize"):
                await session.execute(sa.text(f"SET LOCAL enable_{plan} = off"))
            yield session
            await _count()

    totals = await repair.rebuild(counted)
    assert totals == {"signals": 2, "rebuilt": 1, "rekeyed": 1, "no_asset": 0}
    assert max(rows_read) <= 2 * findings, rows_read


async def test_a_rebuild_cut_midway_goes_on_from_the_last_signal_read(
    db: ScratchDatabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.core import redis as core_redis

    class _Redis:
        def __init__(self) -> None:
            self.values: dict[str, str] = {}

        async def exists(self, key: str) -> bool:
            return key in self.values

        async def get(self, key: str) -> str | None:
            return self.values.get(key)

        async def set(self, key: str, value: str) -> None:
            self.values[key] = value

        async def delete(self, key: str) -> None:
            self.values.pop(key, None)

    client = _Redis()

    async def _client() -> _Redis:
        return client

    monkeypatch.setattr(core_redis, "redis_client", _client)
    monkeypatch.setattr(repair, "BATCH", 2)
    await _record(db, _finding("6", "code:lodash", "low"), now=NOW - timedelta(days=6))
    async with db.sessions() as session:
        session.add_all(_signal(str(n), "low") for n in range(1, 7))
        await session.commit()

    batch, read = repair.rebuild_batch, []

    async def _cut(session: Any, after: uuid.UUID | None, sources: Any) -> Any:
        read.append(after)
        if len(read) == 2:
            raise RuntimeError("canceling statement due to statement timeout")
        return await batch(session, after, sources)

    monkeypatch.setattr(repair, "rebuild_batch", _cut)
    assert await repair.run_upgrade_repair() == {}
    assert set(client.values) == {repair.UPGRADE_PROGRESS_KEY}

    totals = await repair.run_upgrade_repair()
    # The second start asks for the batch the first one lost, never for the first one again.
    assert read[0] is None and read[2] == read[1] is not None
    assert totals == {"signals": 6, "rebuilt": 5, "rekeyed": 1, "no_asset": 0}
    assert set(await _stored(db)) == {f"code:AIKIDO-2026-{n}/lodash" for n in range(1, 7)}
    assert set(client.values) == {repair.UPGRADE_MARKER_KEY}
    assert await repair.run_upgrade_repair() == {}


async def test_every_issue_behind_a_finding_finds_it_by_index(db: ScratchDatabase) -> None:
    async with db.engine.begin() as conn:
        await conn.execute(
            sa.text(
                "INSERT INTO exposure_findings (id, organization_id, source_provider, source_kind, integration_id,"
                " asset_key, finding_key, kind, state, identity_keys, asset_quality, external_id, other_issues,"
                " installed_version, first_seen_at, last_seen_at, created_at, updated_at)"
                " SELECT gen_random_uuid(), :org, 'defender', 'sync', 'd', 'dev-' || d, 'CVE-2026-' || (10000 + f),"
                " 'vulnerability', 'open', '[]', 'weak', d || ':a:' || f, CASE WHEN f = 1 THEN"
                " jsonb_build_object(d || ':b:' || f, jsonb_build_object('installed_version', '9')) END,"
                " '1', :now, :now, :now, :now FROM generate_series(1, 1000) AS d, generate_series(1, 40) AS f"
            ),
            {"org": ORG, "now": NOW},
        )
    async with db.engine.connect() as conn:
        await (await conn.execution_options(isolation_level="AUTOCOMMIT")).execute(sa.text("ANALYZE exposure_findings"))
    signals = [("defender", "5:a:1"), ("defender", "5:b:1"), ("defender", "9:b:1"), ("other", "7:b:1")]
    async with db.sessions() as session:
        found = await ctem_case_asset_table._findings_of(session, ORG, signals)
        assert sorted((f["external_id"], f["installed_version"]) for f in found) == [
            ("5:a:1", "1"),
            ("5:b:1", "9"),
            ("9:b:1", "9"),
        ]
        reads: dict[str, sa.Select[Any]] = {
            "of_signals": sa.select(F).where(F.organization_id == ORG, *ef.of_signals(signals)),
            "close": sa.select(F.id).where(F.organization_id == ORG, exposure_finding_issues.names_issue(["5:b:1"])),
        }
        for name, statement in reads.items():
            compiled = statement.compile(
                dialect=asyncpg.dialect(),  # type: ignore[no-untyped-call]
                compile_kwargs={"render_postcompile": True},
            )
            values = tuple(compiled.params[p] for p in compiled.positiontup or ())
            conn = await session.connection()
            plan = "\n".join(r[0] for r in (await conn.exec_driver_sql(f"EXPLAIN {compiled}", values)).all())
            assert "Seq Scan" not in plan and "ix_exposure_findings_other_issues" in plan, f"{name}: {plan}"


async def test_a_joined_case_backs_the_finding_whatever_came_after(db: ScratchDatabase) -> None:
    from app.models.ctem_case import CtemCase

    await _record(db, _finding("1", CVE, "low"))
    await _record(db, _finding("2", CVE, "high"))
    async with db.sessions() as session:
        case = CtemCase(
            organization_id=ORG,
            vertical="cyber",
            title="C",
            remediation_kind="upgrade",
            keys=["upgrade:lodash"],
            state="new",
            state_since=NOW,
        )
        session.add(case)
        await session.flush()
        signal = _signal("1", "low", state="case_opened", case_id=case.id)
        session.add(signal)
        await session.commit()
        rows = [ef.to_dict(r) for r in (await session.execute(sa.select(F))).scalars()]
        assert await ef.case_backed(session, ORG, rows) == {rows[0]["id"]}
        assert [c["id"] for c in (await ef.all_cases_of_findings(session, ORG, rows))[rows[0]["id"]]] == [str(case.id)]
        assert (await ef.findings_of_case(session, ORG, case.id))["total"] == 1
        # The finding is led by the other issue: the accepted risk of this one still reads it open.
        assert await source_states(session, [signal]) == {signal.id: "open"}


async def test_the_migration_adds_the_column_and_its_index_twice_over(db: ScratchDatabase) -> None:
    module = _migration()

    def _run(conn: sa.Connection, step: str) -> None:
        context = MigrationContext.configure(conn)
        with Operations.context(context), context.begin_transaction():
            getattr(module, step)()

    def _shape(conn: sa.Connection) -> tuple[bool, bool]:
        inspector = sa.inspect(conn)
        return (
            "other_issues" in {c["name"] for c in inspector.get_columns("exposure_findings")},
            "ix_exposure_findings_other_issues" in {i["name"] for i in inspector.get_indexes("exposure_findings")},
        )

    for step, expected in (("downgrade", False), ("downgrade", False), ("upgrade", True), ("upgrade", True)):
        # A connection of its own per step: the migration context owns the transaction, as env.py runs it.
        async with db.engine.connect() as conn:
            await conn.run_sync(_run, step)
        async with db.engine.connect() as conn:
            assert await conn.run_sync(_shape) == (expected, expected), step


def _migration() -> Any:
    path = Path(__file__).parents[1] / "alembic/versions/f6859issues1_add_exposure_finding_other_issues.py"
    spec = importlib.util.spec_from_file_location("f6859issues1", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module
