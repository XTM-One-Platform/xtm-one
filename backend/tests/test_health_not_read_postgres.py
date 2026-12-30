"""What a module check could not read is never a pass (#6611, dev-docs/platform-health.md 4.3 to 4.5), on
PostgreSQL: an OpenCTI, OpenAEV or OpenCRQ that stops sending its snapshot, or sends one without the key a
check reads, leaves its open and dismissed findings as they are; a deleted registration, or a subject gone
from a list that was read, closes them out."""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.models.health_check import STATUS_DISMISSED, STATUS_OPEN, STATUS_RESOLVED, HealthCheckFinding
from app.models.platform_health_snapshot import PlatformHealthSnapshot
from app.models.platform_registration import PlatformRegistration
from app.services.health import engine, openaev_checks, opencrq_checks, opencti_checks
from app.services.health.engine import dismiss_finding
from app.services.health.openaev_agents import OfflineAgents
from app.services.health.snapshots import read_snapshot
from tests.test_provisioning_postgres import _temp_database

pytestmark = pytest.mark.integration

T0 = datetime(2026, 12, 25, 8, 0, tzinfo=UTC)
PASS = timedelta(minutes=5)
OLD = (T0 - timedelta(days=2)).isoformat()

#: Per module, a snapshot that fails every check but the heartbeat.
UNHEALTHY: dict[str, dict[str, Any]] = {
    opencti_checks.MODULE: {
        "connectors": [
            {
                "id": "c1",
                "name": "C1",
                "active": True,
                "updated_at": OLD,
                "works_in_error": 11,
                "starts_last_hour": 12,
            }
        ],
        "rabbitmq": {"queue_messages": 150_000, "consumers": 0},
        "search_engine": {"status": "red", "disk_used_percent": 90},
        "ingestion_lag_seconds": 3600,
    },
    openaev_checks.MODULE: {
        "healthchecks": [{"type": "smtp", "status": "ERROR", "count": 1}],
        "integrations": [{"id": "i1", "name": "I1", "kind": "injector", "updated_at": OLD}],
        "agents": {"total": 4, "offline": 3},
    },
    opencrq_checks.MODULE: {"jobs": [{"kind": "risk-quantification", "health": "failing"}]},
}
#: What the inventory names at every pass: the share of agents offline alone opens nothing (#7380).
OFFLINE = OfflineAgents(servers=(("srv-1", T0 - timedelta(days=2)),))
#: The findings each of them opens.
FINDINGS = {opencti_checks.MODULE: 8, openaev_checks.MODULE: 3, opencrq_checks.MODULE: 1}
MODULES = pytest.mark.parametrize("module", sorted(UNHEALTHY))


@pytest.fixture(autouse=True)
def _xtm_one_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "platform_mode", "xtm_one")


@pytest.fixture(autouse=True)
def _an_offline_server(monkeypatch: pytest.MonkeyPatch) -> None:
    async def read(_db: AsyncSession, _now: datetime) -> OfflineAgents:
        return OFFLINE

    monkeypatch.setattr(openaev_checks, "read_offline_agents", read)


def _kept(snapshot: dict[str, Any]) -> dict[str, Any]:
    kept = read_snapshot({"schema_version": 1, **snapshot})
    assert kept is not None
    return kept


async def _register(db: AsyncSession, module: str) -> tuple[PlatformRegistration, PlatformHealthSnapshot]:
    registration = PlatformRegistration(
        id=uuid.uuid4(),
        platform_identifier=module,
        platform_url="https://module.example.com",
        platform_title=module,
        platform_version="1.0.0",
        status="active",
        last_heartbeat_at=T0,
    )
    db.add(registration)
    await db.flush()
    snapshot = PlatformHealthSnapshot(
        registration_id=registration.id, schema_version=1, snapshot=_kept(UNHEALTHY[module]), received_at=T0
    )
    db.add(snapshot)
    await db.flush()
    return registration, snapshot


async def _run(db: AsyncSession, module: str, steps: Sequence[int]) -> None:
    """One pass of the module's snapshot checks at each step."""
    checks = [c for c in engine.registered_checks() if c.module == module and not c.check_id.endswith(".heartbeat")]
    for step in steps:
        engine._LAST_RUN.clear()
        totals = await engine.run_pass(db, now=T0 + step * PASS, checks=checks)
        assert totals["checks"] == len(checks)


async def _findings(db: AsyncSession) -> list[HealthCheckFinding]:
    return list((await db.execute(select(HealthCheckFinding))).scalars())


async def _opened(db: AsyncSession, module: str, *, dismissed: bool) -> tuple[list[HealthCheckFinding], str]:
    """The module's findings after one failing pass, dismissed without end when asked, and their status."""
    await _run(db, module, [0])
    rows = await _findings(db)
    assert len(rows) == FINDINGS[module] and {r.status for r in rows} == {STATUS_OPEN}
    if dismissed:
        for row in rows:
            await dismiss_finding(db, row.id, reason="Known", by="u", by_name="U", now=T0)
    return rows, STATUS_DISMISSED if dismissed else STATUS_OPEN


@MODULES
@pytest.mark.parametrize("dismissed", [False, True], ids=["open", "dismissed"])
@pytest.mark.asyncio
async def test_a_silent_module_leaves_its_findings_as_they_are(module: str, dismissed: bool) -> None:
    async with _temp_database("hnr_silent") as sessions, sessions() as db:
        _registration, snapshot = await _register(db, module)
        rows, status = await _opened(db, module, dismissed=dismissed)
        # No snapshot since T0: it is stale from the fourth pass on, and gone from the seventh.
        await _run(db, module, [4, 5, 6])
        assert {(r.status, r.pass_streak) for r in rows} == {(status, 0)}
        await db.delete(snapshot)
        await db.flush()
        await _run(db, module, [7, 8, 9])
        assert {(r.status, r.pass_streak, bool(r.dismissal)) for r in rows} == {(status, 0, dismissed)}


@MODULES
@pytest.mark.parametrize("dismissed", [False, True], ids=["open", "dismissed"])
@pytest.mark.asyncio
async def test_a_snapshot_without_the_key_leaves_the_findings_as_they_are(module: str, dismissed: bool) -> None:
    async with _temp_database("hnr_key") as sessions, sessions() as db:
        _registration, snapshot = await _register(db, module)
        rows, status = await _opened(db, module, dismissed=dismissed)
        snapshot.snapshot, snapshot.received_at = _kept({}), T0 + 3 * PASS
        await db.flush()
        await _run(db, module, [1, 2, 3])
        assert {(r.status, r.pass_streak) for r in rows} == {(status, 0)}


@MODULES
@pytest.mark.parametrize("dismissed", [False, True], ids=["open", "dismissed"])
@pytest.mark.asyncio
async def test_a_deleted_registration_closes_its_findings_out(module: str, dismissed: bool) -> None:
    async with _temp_database("hnr_deleted") as sessions, sessions() as db:
        registration, snapshot = await _register(db, module)
        rows, _status = await _opened(db, module, dismissed=dismissed)
        await db.delete(snapshot)
        await db.flush()
        await db.delete(registration)
        await db.flush()
        # Its successor sends nothing yet: that covers its own findings, never those of the one deleted.
        _successor, silent = await _register(db, module)
        await db.delete(silent)
        await db.flush()
        await _run(db, module, [1, 2])
        assert {(r.status, r.dismissal) for r in rows} == {(STATUS_RESOLVED, None)}


@pytest.mark.parametrize("dismissed", [False, True], ids=["open", "dismissed"])
@pytest.mark.asyncio
async def test_a_connector_gone_or_stopped_closes_out_and_one_without_its_values_does_not(dismissed: bool) -> None:
    module = opencti_checks.MODULE
    ids = ("gone", "stopped", "unread")
    failing = {"active": True, "updated_at": OLD, "works_in_error": 11, "starts_last_hour": 12}
    async with _temp_database("hnr_connector") as sessions, sessions() as db:
        _registration, snapshot = await _register(db, module)
        snapshot.snapshot = _kept({"connectors": [{"id": i, "name": i, **failing} for i in ids]})
        await db.flush()
        await _run(db, module, [0])
        if dismissed:
            for row in await _findings(db):
                await dismiss_finding(db, row.id, reason="Known", by="u", by_name="U", now=T0)
        snapshot.snapshot = _kept(
            {
                "connectors": [
                    {"id": "stopped", "name": "stopped", "active": False, "updated_at": OLD, "works_in_error": 0},
                    {"id": "unread", "name": "unread", "active": True},
                ]
            }
        )
        await db.flush()
        await _run(db, module, [1, 2])
        kept = STATUS_DISMISSED if dismissed else STATUS_OPEN
        assert {(r.check_id, r.subject["connector_id"]): r.status for r in await _findings(db)} == {
            (check, connector): kept if connector == "unread" else STATUS_RESOLVED
            for check in ("opencti.connector_stale", "opencti.connector_errors")
            for connector in ids
        } | {
            # An active connector without its starts: OpenCTI read none, so none of its connectors is judged.
            ("opencti.connector_restarting", connector): kept
            for connector in ids
        }
