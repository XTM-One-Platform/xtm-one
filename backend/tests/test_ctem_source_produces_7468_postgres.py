# SPDX-License-Identifier: Apache-2.0

"""#7468 on a real PostgreSQL: the stored findings corrected once, GitLab kept as it is read, the counts per source."""

from __future__ import annotations

import importlib.util
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

import app.models  # noqa: F401 - registers every mapper on Base.metadata
from app.models.ctem_added_source import CtemAddedSource
from app.models.ctem_signal import CtemSignal
from app.models.ctem_signal_route import CtemSignalRoute
from app.models.exposure_finding import ExposureFinding, ExposureFindingCount, ExposureIntake
from app.models.integration import Integration
from app.models.organization import Organization
from app.models.user import User
from app.services import exposure_distribution_opencrq as crq
from app.services import exposure_finding_counts
from app.services import exposure_findings as ef
from app.services.ctem.repairs import finding_kind_correction as correction
from app.services.ctem.signals import signal_sources, signals
from app.services.ctem.sources import added_sources as added
from tests.scratch_database import ALL_TABLES, scratch_database

pytestmark = pytest.mark.integration

NOW = datetime.now(UTC)
OLD = NOW - timedelta(days=3)
_REVISION = (
    Path(__file__).resolve().parents[1] / "alembic" / "versions" / "g7468gitlabsrc1_add_gitlab_signal_sources.py"
)


def _database() -> Any:
    return scratch_database("ctemproduces7468", tables=ALL_TABLES, extensions=("vector",))


async def _organization(session: AsyncSession, role: str = "primary") -> uuid.UUID:
    org = Organization(id=uuid.uuid4(), name=role, role=role, relationship=None if role == "primary" else "customer")
    session.add(org)
    await session.flush()
    return org.id


async def _integration(session: AsyncSession, provider: str, status: str = "connected") -> str:
    owner = User(id=uuid.uuid4(), email=f"{uuid.uuid4()}@example.com", full_name="Owner")
    session.add(owner)
    await session.flush()
    row = Integration(id=uuid.uuid4(), user_id=owner.id, provider=provider, name=f"{provider} A", status=status)
    session.add(row)
    await session.flush()
    return str(row.id)


def _finding(org: uuid.UUID, provider: str, n: int, **kw: Any) -> ExposureFinding:
    values: dict[str, Any] = {
        "organization_id": org,
        "source_provider": provider,
        "source_kind": "sync",
        "integration_id": "i-1",
        "asset_key": f"asset-{n}",
        "finding_key": f"check-{n}",
        "kind": "code_flaw",
        "trigger_path": "code_flaw",
        "state": "fixed" if n % 3 == 0 else "open",
        "identity_keys": [],
        "asset_quality": "stable",
        "external_id": f"ext-{n}",
        "first_seen_at": OLD,
        "last_seen_at": OLD,
        "updated_at": OLD,
    }
    return ExposureFinding(**{**values, **kw})


async def _identity(session: AsyncSession) -> dict[str, tuple[Any, ...]]:
    f = ExposureFinding
    rows = await session.execute(
        select(f.finding_key, f.id, f.asset_key, f.external_id, f.state, f.first_seen_at, f.last_seen_at, f.updated_at)
    )
    return {r[0]: tuple(r[1:]) for r in rows.all()}


async def test_the_stored_configuration_findings_are_corrected_once(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(correction, "BATCH", 4)
    async with _database() as db:
        async with db.engine.connect() as conn:
            await conn.run_sync(lambda sync_conn: exposure_finding_counts.rebuild(sync_conn.engine))
        async with db.sessions() as session:
            org = await _organization(session)
            session.add_all(_finding(org, "wiz", n) for n in range(9))
            session.add(_finding(org, "wiz", 9, trigger_path=None))
            # Already a misconfiguration on the same day: the two daily counts are added together.
            session.add(_finding(org, "wiz", 10, kind="misconfiguration", trigger_path="control_decay"))
            session.add(_finding(org, "prisma_cloud", 11))
            session.add(_finding(org, "wiz", 12, finding_key="CVE-2026-0001"))
            session.add(_finding(org, "snyk", 13))
            session.add(_finding(org, "wiz", 14, kind="secret", trigger_path="credential_leak"))
            await session.commit()
            before = await _identity(session)
            taken = await ef.list_findings(session, org, crq.finding_filter({"finding_kinds": ["code_flaw"]}))

        assert await correction.run_repair() == {"prisma_cloud": 1, "wiz": 10}
        assert await correction.run_repair() == {"prisma_cloud": 0, "wiz": 0}

        async with db.sessions() as session:
            assert await _identity(session) == before
            kinds = await session.execute(
                select(ExposureFinding.source_provider, ExposureFinding.kind, func.count()).group_by(
                    ExposureFinding.source_provider, ExposureFinding.kind
                )
            )
            by_kind = {(p, k): n for p, k, n in kinds.all()}
            assert by_kind == {
                ("wiz", "misconfiguration"): 11,
                ("wiz", "code_flaw"): 1,
                ("wiz", "secret"): 1,
                ("prisma_cloud", "misconfiguration"): 1,
                ("snyk", "code_flaw"): 1,
            }
            counted = await session.execute(
                select(
                    ExposureFindingCount.source_provider, ExposureFindingCount.kind, ExposureFindingCount.findings
                ).where(ExposureFindingCount.metric == "first_seen", ExposureFindingCount.findings != 0)
            )
            assert {(p, k): n for p, k, n in counted.all()} == by_kind
            # A destination on code flaws takes the very same findings as before the correction.
            still = await ef.list_findings(session, org, crq.finding_filter({"finding_kinds": ["code_flaw"]}))
            assert {f["id"] for f in still["findings"]} == {f["id"] for f in taken["findings"]}
            assert taken["findings"]


async def _run(engine: Any, step: str) -> None:
    spec = importlib.util.spec_from_file_location("g7468gitlabsrc1", _REVISION)
    assert spec is not None and spec.loader is not None
    revision = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(revision)

    def call(sync_conn: Any) -> None:
        context = MigrationContext.configure(sync_conn)
        with Operations.context(context), context.begin_transaction():
            getattr(revision, step)()

    async with engine.connect() as conn:
        await conn.run_sync(call)


async def _gitlab(session: AsyncSession) -> tuple[dict[tuple[uuid.UUID, str], bool], list[tuple[Any, ...]]]:
    s, r = CtemAddedSource, CtemSignalRoute
    sources = await session.execute(select(s.organization_id, s.integration_id, s.paused).where(s.provider == "gitlab"))
    routes = await session.execute(
        select(r.organization_id, r.trigger_path, r.integration_id).where(r.source_key == "gitlab:sync")
    )
    return {(o, i): p for o, i, p in sources.all()}, [tuple(row) for row in routes.all()]


async def test_the_upgrade_neither_stops_nor_starts_a_gitlab_read() -> None:
    async with _database() as db:
        async with db.sessions() as session:
            org = await _organization(session)
            untouched = await _organization(session, "tracked")
            read, off, down = [await _integration(session, "gitlab", s) for s in ("connected", "connected", "error")]
            github = await _integration(session, "github")
            session.add(ExposureIntake(integration_id=off, provider="gitlab", enabled=False))
            session.add(CtemAddedSource(organization_id=org, provider="github", integration_id=github))
            await session.commit()
        for _ in range(2):  # idempotent
            await _run(db.engine, "upgrade")
        async with db.sessions() as session:
            sources, routes = await _gitlab(session)
            assert sources == {(org, read): False, (org, off): True, (org, down): False}
            assert routes == [(org, "code_flaw", "")]
            assert all(o != untouched for o, _ in sources)
            maps = await signal_sources.routed_maps(session, org)
            # The one read before is read after; the one whose intake is off stays off.
            assert maps is not None and maps[1].get("gitlab:sync") == {off}
        await _run(db.engine, "downgrade")
        async with db.sessions() as session:
            assert await _gitlab(session) == ({}, [])


def _signal(org: uuid.UUID, n: int, path: str, integration_id: str) -> CtemSignal:
    return CtemSignal(
        organization_id=org,
        trigger_path=path,
        lens="world",
        source_provider="opencti",
        source_external_id=f"e-{n}",
        subject_kind="threat",
        subject_ref=f"r-{n}",
        subject_label=f"R {n}",
        dedupe_key=f"k-{n}",
        state="watchlist",
        evidence={signals.INTEGRATION_EVIDENCE: integration_id},
        first_seen_at=NOW,
        observed_at=NOW,
        last_seen_at=NOW,
        recorded_via="listener",
        recorded_by="system",
    )


async def test_each_source_shows_its_own_items_counts_and_switches(monkeypatch: pytest.MonkeyPatch) -> None:
    async with _database() as db, db.sessions() as session:
        org = await _organization(session)
        first, second = [await _integration(session, "opencti") for _ in range(2)]
        for iid in (first, second):
            session.add(CtemAddedSource(organization_id=org, provider="opencti", integration_id=iid))
            session.add(
                CtemSignalRoute(
                    organization_id=org,
                    trigger_path="relevant_threat",
                    source_key="opencti:listener",
                    integration_id=iid,
                )
            )
        # The third-party path is routed for the first integration alone.
        session.add(
            CtemSignalRoute(
                organization_id=org,
                trigger_path="third_party_event",
                source_key="opencti:listener",
                integration_id=first,
            )
        )
        plan = [("relevant_threat", first)] * 3 + [("third_party_event", first)] + [("relevant_threat", second)] * 2
        session.add_all(_signal(org, n, path, iid) for n, (path, iid) in enumerate(plan))
        await session.commit()

        page = await added.list_sources(session, org)
        rows = {r["integration_id"]: {i["item"]: i for i in r["produces"]} | {"row": r} for r in page["sources"]}
        assert rows[first]["threat"]["signals_30d"] == 3 and rows[second]["threat"]["signals_30d"] == 2
        assert rows[first]["third_party_event"]["on"] is True
        assert rows[second]["third_party_event"]["on"] is False
        for iid in (first, second):
            row = rows[iid]["row"]
            assert sum(i["signals_30d"] for i in row["produces"]) == row["signals_30d"]
            assert row["signals_unread"] is False
        assert {r["integration_id"] for r in (await added.list_sources(session, org, kinds=["threat"]))["sources"]} == {
            first,
            second,
        }
        assert (await added.list_sources(session, org, kinds=["risky_account"]))["total"] == 0

        # A read past its limit: no count, said, and the session goes on with its own timeout.
        limit = (await session.execute(text("SHOW statement_timeout"))).scalar_one()

        async def slow(db_: AsyncSession, **_kw: Any) -> Any:
            await db_.execute(text("SELECT pg_sleep(5)"))

        monkeypatch.setattr(signals, "ACTIVITY_TIMEOUT_MS", 50)
        monkeypatch.setattr(signals, "activity_by_path", slow)
        unread = (await added.list_sources(session, org))["sources"]
        assert all(r["signals_unread"] and r["signals_30d"] is None for r in unread)
        assert all(i["signals_30d"] is None for r in unread for i in r["produces"])
        assert (await session.execute(text("SHOW statement_timeout"))).scalar_one() == limit
