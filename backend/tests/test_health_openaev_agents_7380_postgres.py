# SPDX-License-Identifier: Apache-2.0

"""#7380 on PostgreSQL: the offline servers the stored inventory names open one warning, and it resolves."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

import app.models  # noqa: F401 - registers every mapper on Base.metadata
from app.core.config import settings
from app.integrations.providers.openaev.inventory_reads import openaev_asset
from app.models.health_check import STATUS_OPEN, STATUS_RESOLVED, HealthCheckFinding
from app.models.organization import Organization
from app.models.organization_asset_record import OrganizationAssetRecord
from app.models.organization_profile import OrganizationContextSync, OrganizationProfileRecord
from app.models.platform_health_snapshot import PlatformHealthSnapshot
from app.models.platform_registration import PlatformRegistration
from app.services.health import engine, openaev_checks
from app.services.health.openaev_agents import read_offline_agents
from app.services.inventory import asset_records
from app.services.inventory.connectors.microsoft import defender_machine_row
from tests.scratch_database import ALL_TABLES, scratch_database

pytestmark = pytest.mark.integration

NOW = datetime(2026, 12, 30, 9, 0, tzinfo=UTC)
#: The machines a fact beyond their system shows to be servers, the longest offline first.
SERVERS = ["win-server", "typed-server", "linux-server", "cloud-server"]
CHECKS = [
    c
    for c in engine.registered_checks()
    if c.module == openaev_checks.MODULE and c.check_id == "openaev.agents_offline"
]


def _asset(
    sync: OrganizationContextSync, name: str, days: float, platform: str = "Windows", **kw: Any
) -> dict[str, Any]:
    seen = (NOW - timedelta(days=days)).isoformat().replace("+00:00", "Z")
    raw = {
        "asset_id": f"aev-{name}",
        "asset_name": name,
        "asset_hostname": name,
        "asset_category": "HOST",
        "endpoint_platform": platform,
        "asset_status": "INACTIVE",
        "asset_last_seen": seen,
        **kw,
    }
    entry = openaev_asset(raw)
    assert entry is not None
    return {**entry.model_dump(mode="json"), "sync_id": str(sync.id)}


def _defender(name: str, subcategory: str) -> dict[str, Any]:
    return {
        "name": name,
        "hostname": name,
        "category": "host",
        "subcategory": subcategory,
        "source": "defender",
        "external_id": f"mde-{name}",
    }


def _linux(name: str, **kw: Any) -> dict[str, Any]:
    return defender_machine_row({"id": f"mde-{name}", "computerDnsName": name, "osPlatform": "Ubuntu", **kw})


async def _store(db: AsyncSession, org: Organization, *rows: dict[str, Any]) -> None:
    for source in dict.fromkeys(r["source"] for r in rows):
        mine = [r for r in rows if r["source"] == source]
        await asset_records.upsert_records(db, org.id, mine, origin="sync:test", actor="")
    await db.flush()


async def _pass(db: AsyncSession, now: datetime) -> None:
    engine._LAST_RUN.clear()
    await engine.run_pass(db, now=now, checks=CHECKS)


async def test_the_servers_the_inventory_knows_to_be_offline_open_one_warning(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "platform_mode", "xtm_one")
    async with (
        scratch_database("healthagents7380", tables=ALL_TABLES, extensions=("vector",)) as scratch,
        scratch.sessions() as db,
    ):
        assert (await read_offline_agents(db, NOW)).servers == ()
        org = Organization(id=uuid.uuid4(), name="Fake estate", role="primary", relationship=None)
        registration = PlatformRegistration(
            id=uuid.uuid4(),
            platform_identifier="openaev",
            platform_url="https://openaev.example.com",
            platform_title="openaev",
            platform_version="3.0.0",
            status="active",
            last_heartbeat_at=NOW,
        )
        sync = OrganizationContextSync(
            id=uuid.uuid4(),
            section="assets",
            source="openaev",
            frequency="hourly",
            last_run_at=NOW - timedelta(minutes=10),
            last_result={},
        )
        db.add_all([org, registration, sync])
        await db.flush()
        db.add(OrganizationProfileRecord(organization_id=org.id, revision=1, profile={}, source="api"))
        snapshot = PlatformHealthSnapshot(
            registration_id=registration.id,
            schema_version=1,
            snapshot={"agents": {"total": 9, "offline": 8}},
            received_at=NOW,
        )
        db.add(snapshot)
        await db.flush()
        await _store(
            db,
            org,
            _asset(sync, "win-server", 4),
            _defender("win-server", "server"),
            _asset(sync, "win-laptop", 4),
            _defender("win-laptop", "laptop"),
            _asset(sync, "win-alone", 4),
            _asset(sync, "linux-server", 2, "Linux"),
            _linux("linux-server", vmMetadata={"cloudProvider": "Azure"}),
            # Typed by its system alone, in OpenAEV and in Defender: maybe somebody's laptop.
            _asset(sync, "linux-laptop", 5, "Linux"),
            _linux("linux-laptop"),
            _asset(sync, "linux-alone", 5, "Linux"),
            # OpenAEV knows no platform for it: only Defender's cloud says it is a server.
            _asset(sync, "cloud-server", 1.5, "Unknown"),
            _linux("cloud-server", vmMetadata={"cloudProvider": "Azure"}),
            # A person typed these two.
            _asset(sync, "typed-server", 3, "Linux"),
            _linux("typed-server"),
            {**_defender("typed-server", "server"), "source": "manual", "external_id": "hand-1"},
            _asset(sync, "typed-laptop", 3, "Linux"),
            _linux("typed-laptop", vmMetadata={"cloudProvider": "Azure"}),
            {**_defender("typed-laptop", "laptop"), "source": "manual", "external_id": "hand-2"},
            _asset(sync, "linux-up", 0.01, "Linux", asset_status="ACTIVE"),
            _asset(sync, "linux-no-agent", 4, "Linux", asset_status="AGENTLESS"),
            _asset(sync, "linux-retired", 4, "Linux", asset_metadata={"cmdb_state": "retired"}),
            _asset(sync, "linux-long-gone", 40, "Linux"),
            _asset(sync, "linux-missing", 4, "Linux"),
        )
        missing = (
            await db.execute(select(OrganizationAssetRecord).where(OrganizationAssetRecord.name == "linux-missing"))
        ).scalar_one()
        missing.missing_since = NOW - timedelta(days=1)
        await db.flush()

        offline = await read_offline_agents(db, NOW)
        assert [name for name, _seen in offline.servers] == SERVERS
        assert (offline.personal, offline.unknown, offline.unread) == (2, 3, False)

        await _pass(db, NOW)
        await _pass(db, NOW + timedelta(minutes=5))
        (finding,) = (await db.execute(select(HealthCheckFinding))).scalars().all()
        assert finding.status == STATUS_OPEN and finding.severity == "warning"
        assert [s["name"] for s in finding.evidence["values"]["servers"]] == SERVERS

        # The sync fails: the warning stays, nothing says the servers are back.
        sync.last_result = {"error": "refused"}
        await db.flush()
        for minutes in (10, 15):
            await _pass(db, NOW + timedelta(minutes=minutes))
        assert finding.status == STATUS_OPEN

        # They answer again at the next sync: the warning resolves.
        sync.last_result = {}
        await _store(
            db,
            org,
            _asset(sync, "win-server", 0.01, asset_status="ACTIVE"),
            _asset(sync, "linux-server", 0.01, "Linux", asset_status="ACTIVE"),
            _asset(sync, "typed-server", 0.01, "Linux", asset_status="ACTIVE"),
            _asset(sync, "cloud-server", 0.01, "Unknown", asset_status="ACTIVE"),
        )
        for minutes in (12, 14):
            await _pass(db, NOW + timedelta(minutes=minutes))
        assert finding.status == STATUS_RESOLVED
