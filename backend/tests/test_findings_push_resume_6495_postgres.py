"""#6495 on PostgreSQL: a findings push reads bounded pages and resumes after the last page OpenCRQ accepted.

The whole path runs (``run_due_syncs`` to the OpenCRQ calls); only OpenCRQ, Redis and the run-as user are stubbed.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import event, select, text, update

import app.models  # noqa: F401 - registers every mapper on Base.metadata
from app.core.database import Base
from app.integrations.providers.opencrq import _common as crq_api
from app.models.exposure_finding import ExposureFinding as F
from app.models.organization import Organization
from app.models.organization_profile import OrganizationContextSync
from app.services import audit
from app.services import exposure_distribution as dist
from app.services import exposure_distribution_opencrq as ev
from app.services import exposure_findings as ef
from app.services import exposure_findings_push as push
from app.services.inventory import opencrq_primary_assets, outbound_opencrq, outbound_opencti
from app.services.inventory import sync as osync
from tests.opencrq_stub import stub_trpc
from tests.scratch_database import ScratchDatabase, scratch_database

pytestmark = pytest.mark.integration

ORG = uuid.uuid4()
NOW = datetime(2026, 12, 21, 1, 11, tzinfo=UTC)
REPO_KEY = "github.com:repository:42"
ASSETS = {
    "a-repo": [{"name": "acme/api", "category": "source_code", "cloud_resource_id": REPO_KEY, "source": "github"}]
}
PAGE = 100
OPEN = 350

_INSERT = text(
    "INSERT INTO exposure_findings (id, organization_id, source_provider, source_kind, integration_id,"
    " asset_key, finding_key, kind, state, title, main_value, identity_keys, asset_quality,"
    " first_seen_at, last_seen_at, created_at, updated_at)"
    " SELECT gen_random_uuid(), :org, 'dependabot', 'sync', :integration, :asset, 'CVE-2026-' || (10000 + n),"
    " 'vulnerability', :state, 'F', 'F', '[]', 'stable', :at, CAST(:at AS timestamptz) - n * interval '1 millisecond',"
    " :at, :at FROM generate_series(1, :rows) n"
)


async def _insert(db: ScratchDatabase, *, rows: int, state: str = "open", integration: str = "a", at: datetime) -> None:
    async with db.engine.begin() as conn:
        await conn.execute(
            _INSERT, {"org": ORG, "integration": integration, "asset": REPO_KEY, "state": state, "at": at, "rows": rows}
        )


@pytest.fixture
async def db() -> AsyncIterator[ScratchDatabase]:
    tables = [
        Base.metadata.tables[t] for t in ("exposure_findings", "organization_assets", "organization_context_syncs")
    ]
    async with scratch_database("push6495", tables=tables) as scratch:
        async with scratch.sessions() as session:
            session.add(Organization(id=ORG, name="A", role="primary", relationship=None))
            await session.commit()
        yield scratch


class _OpenCrq:
    """An OpenCRQ holding the evidence it was sent; *before* runs ahead of each evidence push, by its number."""

    def __init__(self, db: ScratchDatabase) -> None:
        self.db = db
        self.held: set[str] = set()
        self.pushes: list[list[str]] = []
        self.withdrawn: list[str] = []
        self.connections: list[int] = []
        self.before: Any = None

    async def trpc(self, _url: str, _headers: Any, procedure: str, _label: str, **kwargs: Any) -> tuple[Any, Any]:
        items = (kwargs.get("input") or {}).get("findings") or []
        ids = [i["externalId"] for i in items]
        self.connections.append(self.db.engine.pool.checkedout())  # type: ignore[attr-defined]
        if procedure == ev.EVIDENCE_PROCEDURE:
            if self.before is not None:
                self.before(len(self.pushes) + 1)
            self.pushes.append(ids)
            self.held.update(ids)
            return {"items": [{"source": i["source"], "externalId": i["externalId"]} for i in items]}, None
        if procedure == ev.EVIDENCE_WITHDRAW_PROCEDURE:
            self.withdrawn.extend(ids)
            self.held.difference_update(ids)
        return {"items": []}, None


@pytest.fixture
async def opencrq(db: ScratchDatabase, monkeypatch: pytest.MonkeyPatch) -> _OpenCrq:
    module = _OpenCrq(db)

    def answers(value: Any) -> Any:
        async def stub(*_a: Any, **_k: Any) -> Any:
            return value

        return stub

    stub_trpc(monkeypatch, module.trpc)
    monkeypatch.setattr(crq_api, "_resolve_tenant", answers(("t", None)))
    monkeypatch.setattr(opencrq_primary_assets, "_opencrq_connection", answers(("https://crq", {})))
    monkeypatch.setattr(outbound_opencrq, "served_features", answers((True, True, frozenset(), frozenset())))
    monkeypatch.setattr(outbound_opencrq, "_xtm_one_assets", answers(ASSETS))
    monkeypatch.setattr(push, "_organization_id", answers(ORG))
    monkeypatch.setattr(osync, "_take_lock", answers(True))
    monkeypatch.setattr(osync, "_release_lock", answers(None))
    monkeypatch.setattr(osync, "_refresh_lock", answers(None))
    monkeypatch.setattr(osync, "_owner", answers((SimpleNamespace(id=uuid.uuid4()), "")))
    monkeypatch.setattr(audit, "log_audit", answers(None))
    monkeypatch.setattr(ev, "PAGE_SIZE", PAGE)
    await _insert(db, rows=OPEN, at=NOW)
    async with db.sessions() as session:
        session.add(
            OrganizationContextSync(
                section="findings",
                source="opencrq",
                direction="outbound",
                frequency="daily",
                filters={"findings": True},
                next_run_at=NOW,
            )
        )
        await session.commit()
    return module


async def _tick(db: ScratchDatabase) -> OrganizationContextSync:
    """One scheduler tick with the sync due; answers its row as stored after it."""
    async with db.sessions() as session:
        await session.execute(update(OrganizationContextSync).values(next_run_at=NOW))
        await session.commit()
    try:
        async with db.sessions() as session:
            await osync.run_due_syncs(session)
    except asyncio.CancelledError:
        pass  # the worker's shutdown goes on once the run is recorded
    return await _row(db)


async def _row(db: ScratchDatabase) -> OrganizationContextSync:
    async with db.sessions() as session:
        row: OrganizationContextSync = (await session.execute(select(OrganizationContextSync))).scalar_one()
        return row


async def _open_ids(db: ScratchDatabase) -> list[str]:
    async with db.sessions() as session:
        query = select(F.id).where(F.state == "open").order_by(F.last_seen_at.desc(), F.id.desc())
        return [str(i) for i in (await session.execute(query)).scalars()]


def _kept(row: OrganizationContextSync) -> set[str]:
    return {k.rsplit(":", 1)[1] for k in row.outbound_ids if k.startswith(ev.EVIDENCE_PREFIX)}


def _read_times_out(monkeypatch: pytest.MonkeyPatch, *, page: int) -> None:
    """The *page*-th page read of the next run is cancelled by PostgreSQL's own statement timeout."""
    real, reads = ef.list_findings, [0]

    async def list_findings(session: Any, *args: Any, **kwargs: Any) -> Any:
        reads[0] += 1
        if reads[0] == page:
            await session.execute(text("SET LOCAL statement_timeout = 50"))
            await session.execute(text("SELECT pg_sleep(5)"))
        return await real(session, *args, **kwargs)

    monkeypatch.setattr(ef, "list_findings", list_findings)


async def _cut_after_two_pages(
    db: ScratchDatabase, opencrq: _OpenCrq, monkeypatch: pytest.MonkeyPatch, how: str
) -> OrganizationContextSync:
    if how == "timeout":
        with monkeypatch.context() as patch:
            _read_times_out(patch, page=3)
            return await _tick(db)

    def stop(number: int) -> None:
        if number == 3:
            raise asyncio.CancelledError

    opencrq.before = stop
    row = await _tick(db)
    opencrq.before = None
    return row


@pytest.mark.parametrize("how", ["timeout", "shutdown"])
async def test_a_push_cut_mid_way_resumes_after_the_last_accepted_page(
    db: ScratchDatabase, opencrq: _OpenCrq, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    ids = await _open_ids(db)
    row = await _cut_after_two_pages(db, opencrq, monkeypatch, how)
    assert row.last_result and row.last_result["error"] and row.last_result["transient"]
    assert bool(row.last_result.get("interrupted")) == (how == "shutdown")
    assert dist.resume_cursor(row)[1] == uuid.UUID(ids[2 * PAGE - 1])
    assert _kept(row) == set(ids[: 2 * PAGE])  # the evidence ids of the accepted pages survive the failure

    opencrq.pushes.clear()
    row = await _tick(db)
    assert [i for page in opencrq.pushes for i in page] == ids[2 * PAGE :]  # not from the first finding
    assert opencrq.held == set(ids) == _kept(row)
    assert row.last_result and row.last_result["error"] is None
    assert row.last_result["distribution"]["last_success_at"]
    assert dist.resume_cursor(row) is None


@pytest.mark.parametrize("how", ["timeout", "shutdown"])
async def test_a_resumed_run_withdraws_nothing_and_the_next_whole_read_withdraws_what_closed(
    db: ScratchDatabase, opencrq: _OpenCrq, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    ids = await _open_ids(db)
    await _cut_after_two_pages(db, opencrq, monkeypatch, how)
    closed = ids[5]  # sent by the cut run, closed before the next good one
    async with db.sessions() as session:
        await session.execute(update(F).where(F.id == uuid.UUID(closed)).values(state="fixed"))
        await session.commit()
    row = await _tick(db)
    assert opencrq.withdrawn == [] and closed in _kept(row)  # the resumed run did not read the first pages
    row = await _tick(db)
    assert opencrq.withdrawn == [closed]
    assert opencrq.held == set(ids) - {closed} == _kept(row)


async def test_no_connection_is_held_while_opencrq_is_called(db: ScratchDatabase, opencrq: _OpenCrq) -> None:
    if not hasattr(db.engine.pool, "checkedout"):
        open_now = [0]
        opencrq.db = SimpleNamespace(engine=SimpleNamespace(pool=SimpleNamespace(checkedout=lambda: open_now[0])))  # type: ignore[assignment]
        event.listen(db.engine.sync_engine, "checkout", lambda *_: open_now.__setitem__(0, open_now[0] + 1))
        event.listen(db.engine.sync_engine, "checkin", lambda *_: open_now.__setitem__(0, open_now[0] - 1))
    await _tick(db)
    assert len(opencrq.pushes) == 4 and set(opencrq.connections) == {0}


async def _statements_rows(db: ScratchDatabase, read: Any) -> list[int]:
    """The rows each SELECT of *read* walked: ``EXPLAIN ANALYZE`` just before it, in its own transaction."""
    walked: list[int] = []

    def before(conn: Any, _cur: Any, statement: str, parameters: Any, _ctx: Any, _many: Any) -> None:
        if statement.startswith("SELECT") and "FROM exposure_findings" in statement:
            plan = conn.exec_driver_sql(f"EXPLAIN (ANALYZE, FORMAT JSON) {statement}", parameters).scalar_one()
            walked.append(_walked(plan[0]["Plan"]))

    event.listen(db.engine.sync_engine, "before_cursor_execute", before)
    try:
        await read()
    finally:
        event.remove(db.engine.sync_engine, "before_cursor_execute", before)
    return walked


def _walked(node: dict[str, Any]) -> int:
    if "Scan" in node["Node Type"]:  # a bitmap heap scan reads the rows its index scan found: counted once
        return int(node.get("Rows Removed by Filter", 0)) + int(node["Actual Rows"])
    return sum(_walked(child) for child in node.get("Plans", []))


@pytest.mark.parametrize("analyzed", [True, False])  # without statistics the planner prefers a sort of every row left
@pytest.mark.parametrize("module", ["opencrq", "opencti"])
async def test_a_page_read_across_a_long_run_of_rejected_rows_stays_bounded(
    db: ScratchDatabase, monkeypatch: pytest.MonkeyPatch, module: str, analyzed: bool
) -> None:
    monkeypatch.setattr(ef, "SCAN_ROWS", 1_000)
    pages, size = (ev, "PAGE_SIZE") if module == "opencrq" else (outbound_opencti, "FINDINGS_PAGE")
    monkeypatch.setattr(pages, size, PAGE)
    await _insert(db, rows=150, integration="a", at=NOW)
    await _insert(db, rows=20_000, integration="b", state="fixed", at=NOW - timedelta(minutes=1))
    await _insert(db, rows=150, integration="c", at=NOW - timedelta(minutes=2))
    if analyzed:
        async with db.engine.connect() as conn:
            await (await conn.execution_options(isolation_level="AUTOCOMMIT")).execute(
                text("VACUUM (ANALYZE, PARALLEL 0) exposure_findings")
            )
    read: list[str] = []

    async def whole() -> None:
        async with db.sessions() as session:
            pager = pages.finding_pages(session, ORG, {"findings": True})
            async for page in pager.pages_iter():
                read.extend(f["id"] for f in page)
            assert pager.whole
            assert (await session.execute(text("SHOW enable_sort"))).scalar_one() == "on"  # put back after each page

    walked = await _statements_rows(db, whole)
    assert read == await _open_ids(db)  # every open finding once, in order: the bound skips none
    assert max(walked) <= 1_000


async def test_a_pushed_page_is_stamped_by_its_rows_and_not_again_the_same_day(db: ScratchDatabase) -> None:
    await _insert(db, rows=10, integration="a", at=NOW)
    await _insert(db, rows=10, integration="b", at=NOW)  # the same ten CVEs, seen by another integration
    async with db.sessions() as session:
        ids = [str(i) for i in (await session.execute(select(F.id).where(F.integration_id == "a"))).scalars()]
        assert await ef.mark_ids_used(session, organization_id=ORG, ids=ids, now=NOW) == 10
        assert await ef.mark_ids_used(session, organization_id=ORG, ids=ids, now=NOW + timedelta(hours=1)) == 0
        assert await ef.mark_ids_used(session, organization_id=ORG, ids=ids, now=NOW + timedelta(hours=7)) == 10


async def test_a_stamp_that_fails_leaves_the_transaction_usable(db: ScratchDatabase) -> None:
    await _insert(db, rows=1, at=NOW)
    async with db.sessions() as session, db.sessions() as other:
        found = str((await session.execute(select(F.id))).scalar_one())
        await other.execute(select(F).with_for_update())
        await session.execute(text("SET LOCAL statement_timeout = 100"))
        assert await ef.mark_ids_used(session, organization_id=ORG, ids=[found]) == 0
        assert (await session.execute(select(F.id))).scalar_one()
