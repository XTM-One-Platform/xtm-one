"""#6303 on PostgreSQL: the exposure findings reads behind a slow case page are answered by an index.

Measured on ctem.one (21 Dec 2026): each open of a case with signals read every finding of the
organization to match them by source id (3.5 to 14 s), the running versions of the endpoint findings
hit the statement timeout, and page N of a destination push walked the pages before it again. On a
seeded store, each statement as the code writes it:

- reads the index made for it (``EXPLAIN`` of the very statement executed);
- answers what the former statement answered.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import and_, func, or_, select, text, tuple_
from sqlalchemy.dialects.postgresql import asyncpg

import app.models  # noqa: F401 - registers every mapper on Base.metadata
from app.core.database import Base
from app.models.exposure_finding import ExposureFinding as F
from app.models.organization import Organization
from app.services import exposure_findings as ef
from app.services.ctem.assets import primary_assets as ctem_primary_assets
from app.services.ctem.cases import case_asset_table as ctem_case_asset_table
from app.services.inventory import outbound_opencti
from tests.scratch_database import ScratchDatabase, scratch_database

pytestmark = pytest.mark.integration

ORG = uuid.uuid4()
NOW = datetime.now(UTC)
#: Devices, and the open findings of each: the store holds DEVICES * PER_DEVICE rows and as many fixed ones.
DEVICES, PER_DEVICE = 1_000, 40


class _Spy:
    """The session, keeping every statement executed on it."""

    def __init__(self, session: Any) -> None:
        self.session, self.statements = session, []  # type: ignore[var-annotated]

    async def execute(self, statement: Any) -> Any:
        self.statements.append(statement)
        return await self.session.execute(statement)


async def _plan(session: Any, statement: Any) -> str:
    dialect = asyncpg.dialect()  # type: ignore[no-untyped-call]
    compiled = statement.compile(dialect=dialect, compile_kwargs={"render_postcompile": True})
    values = tuple(compiled.params[name] for name in compiled.positiontup)
    conn = await session.connection()
    return "\n".join(row[0] for row in (await conn.exec_driver_sql(f"EXPLAIN {compiled}", values)).all())


async def _vacuum_until_all_visible(scratch: ScratchDatabase) -> None:
    """VACUUM the store until every page is all-visible, the state an index-only scan is costed on.

    A snapshot open elsewhere in the database while VACUUM runs (an autovacuum worker's ANALYZE) keeps pages
    out of the visibility map, and the planner then prefers ``ix_exposure_findings_org_asset`` on this store.
    """
    pages = text("SELECT relpages, relallvisible FROM pg_class WHERE oid = 'exposure_findings'::regclass")
    async with scratch.engine.connect() as conn:
        autocommit = await conn.execution_options(isolation_level="AUTOCOMMIT")
        for _ in range(60):
            await autocommit.execute(text("VACUUM ANALYZE exposure_findings"))
            total, visible = (await autocommit.execute(pages)).one()
            if total and visible == total:
                return
            await asyncio.sleep(0.5)
    pytest.fail(f"VACUUM left {total - visible} of {total} pages not all-visible: a snapshot stays open")


@pytest.fixture
async def db() -> AsyncIterator[ScratchDatabase]:
    names = ("exposure_findings", "organization_assets", "organization_asset_sources")
    tables = [Base.metadata.tables[t] for t in names]
    async with scratch_database("findings6303", tables=tables) as scratch:
        async with scratch.sessions() as session:
            session.add(Organization(id=ORG, name="A", role="primary", relationship=None))
            await session.commit()
        async with scratch.engine.begin() as conn:
            await conn.execute(
                text(
                    "INSERT INTO exposure_findings (id, organization_id, source_provider, source_kind, integration_id,"
                    " asset_key, finding_key, kind, state, title, main_value, identity_keys, asset_quality, asset_id,"
                    " external_id, installed_version, first_seen_at, last_seen_at, created_at, updated_at)"
                    " SELECT gen_random_uuid(), :org, 'defender', 'sync', 'd', 'dev-' || d,"
                    " s || '-CVE-2026-' || (10000 + f), 'vulnerability', s, 'F', 'F', '[]', 'weak',"
                    " CAST(md5('dev-' || d) AS uuid), 'ext-' || s || '-' || d || '-' || f, '1.' || f,"
                    # Forty findings share each sighting: the cursor's id decides inside a page.
                    " CAST(:now AS timestamptz) - d * interval '1 minute',"
                    " CAST(:now AS timestamptz) - d * interval '1 minute', :now, :now"
                    " FROM generate_series(1, :devices) AS d, generate_series(1, :per_device) AS f,"
                    " unnest(ARRAY['open', 'fixed']) AS s"
                ),
                {"org": ORG, "now": NOW, "devices": DEVICES, "per_device": PER_DEVICE},
            )
            await conn.execute(text("UPDATE exposure_findings SET finding_key = replace(finding_key, 'open-', '')"))
        await _vacuum_until_all_visible(scratch)
        yield scratch


async def test_the_findings_of_a_case_are_read_by_their_source_id(db: ScratchDatabase) -> None:
    signals = [("defender", f"ext-open-{d}-7") for d in range(1, 31)] + [("other", "ext-open-40-7")]
    async with db.sessions() as session:
        spy = _Spy(session)
        found = await ctem_case_asset_table._findings_of(spy, ORG, signals)  # type: ignore[arg-type]
        plan = await _plan(session, spy.statements[0])
        former = (
            await session.execute(
                select(F.external_id).where(
                    F.organization_id == ORG, tuple_(func.lower(F.source_provider), F.external_id).in_(signals)
                )
            )
        ).scalars()
        # Another provider's signal with the same id matches nothing: the pair still decides.
        assert sorted(f["external_id"] for f in found) == sorted(former) == sorted(e for _p, e in signals[:30])
    assert "ix_exposure_findings_org_external" in plan and "Seq Scan" not in plan, plan


async def test_the_endpoint_versions_are_read_per_batch_on_the_partial_index(
    db: ScratchDatabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with db.sessions() as session:
        ids = list((await session.execute(select(F.asset_id).distinct().order_by(F.asset_id).limit(600))).scalars())
        monkeypatch.setattr(ctem_primary_assets, "MAX_FINDING_VERSIONS", 100_000)
        spy = _Spy(session)
        rows = await ctem_primary_assets._endpoint_finding_versions(spy, ORG, ids)  # type: ignore[arg-type]
        assert len(spy.statements) == 3, "600 assets are three batches of at most 250"
        plan = await _plan(session, spy.statements[0])
        former = (
            await session.execute(
                select(F.asset_id, F.finding_key, F.installed_version)
                .where(F.asset_id.in_(ids), F.state == "open", F.finding_key.like("CVE-%"))
                .distinct()
            )
        ).all()
        assert {tuple(r) for r in rows} == {tuple(r) for r in former} and len(former) == 600 * PER_DEVICE

        # Capped: every batch keeps a share, never the first assets alone.
        monkeypatch.setattr(ctem_primary_assets, "MAX_FINDING_VERSIONS", 300)
        capped = await ctem_primary_assets._endpoint_finding_versions(session, ORG, ids)
        assert len(capped) == 300
        held = {r[0] for r in capped}
        assert all(held & set(ids[start : start + 250]) for start in (0, 250, 500))
    assert "ix_exposure_findings_open_versions" in plan and "Seq Scan" not in plan, plan


async def test_a_push_page_starts_at_its_cursor(db: ScratchDatabase) -> None:
    async with db.sessions() as session:
        # A cursor inside a sighting forty findings share, deep in the order.
        at = NOW - timedelta(minutes=900)
        same = select(F.id).where(F.last_seen_at == at, F.state == "open").order_by(F.id.desc())
        cursor = (at, list((await session.execute(same)).scalars())[10])

        spy = _Spy(session)
        pager = outbound_opencti.finding_pages(spy, ORG, {}, start=cursor)  # type: ignore[arg-type]
        read = [row["id"] async for page in pager.pages_iter() for row in page]
        former = (
            select(F.id)
            .where(
                F.organization_id == ORG,
                F.state == "open",
                or_(F.last_seen_at < cursor[0], and_(F.last_seen_at == cursor[0], F.id < cursor[1])),
            )
            .order_by(F.last_seen_at.desc(), F.id.desc())
        )
        assert read == [str(i) for i in (await session.execute(former)).scalars()]
        assert len(read) == 100 * PER_DEVICE + PER_DEVICE - 11
        assert await ef.count_after(session, ORG, outbound_opencti.finding_filter({}), cursor) == len(read)
        plan = await _plan(session, spy.statements[1])  # statement 0 keeps the reads in index order (#6495)
    # The cursor is where the index scan starts (Index Cond), never a filter over the pages before it.
    condition = next((line for line in plan.splitlines() if "Index Cond" in line), "")
    assert "ix_exposure_findings_org_last_seen" in plan and "ROW(last_seen_at, id) <" in condition, plan
