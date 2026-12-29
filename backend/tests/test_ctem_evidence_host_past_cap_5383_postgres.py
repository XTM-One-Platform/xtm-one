"""The keyed inventory read of #5383 on a real PostgreSQL: an evidence host is found by name, hostname or IP."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

import app.models  # noqa: F401 - registers every mapper on Base.metadata
from app.models.organization import Organization
from app.models.organization_profile import OrganizationProfileRecord
from app.services.ctem.scoping import scope_gate_store as store
from app.services.inventory import asset_records as records
from tests.scratch_database import ALL_TABLES, scratch_database

pytestmark = pytest.mark.integration


@asynccontextmanager
async def _database() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    async with scratch_database("ctemevidencecap", tables=ALL_TABLES, extensions=("vector",)) as db:
        yield db.sessions


@pytest.mark.asyncio
async def test_the_evidence_hosts_are_read_by_name_hostname_and_address() -> None:
    async with _database() as sessions:
        async with sessions() as session:
            org = Organization(id=uuid.uuid4(), name="A", role="primary", relationship=None)
            session.add(org)
            await session.flush()
            session.add(
                OrganizationProfileRecord(
                    organization_id=org.id, revision=1, profile={"assets_exposure": []}, source="api"
                )
            )
            await session.flush()
            await records.ensure_records(session, org.id)
            await records.upsert_records(
                session,
                org.id,
                [
                    {"name": "WS-0042", "category": "host", "source": "defender", "external_id": "d-42"},
                    {
                        "name": "Workstation 7",
                        "category": "host",
                        "source": "intune",
                        "external_id": "i-7",
                        "hostname": "ws-0007",
                        "ip": ["10.0.0.7"],
                    },
                    {"name": "unrelated", "category": "host", "source": "intune", "external_id": "i-9"},
                    {
                        "name": "Laptop 5",
                        "category": "host",
                        "source": "intune",
                        "external_id": "edr-5",
                        "mac": ["AA:BB:CC:00:11:22"],
                    },
                ],
                origin="sync:test",
                actor="sync:test",
            )
            await session.commit()
        async with sessions() as session:
            by_name = await store._evidence_inventory_rows(session, org.id, ["ws-0042"])
            by_host = await store._evidence_inventory_rows(session, org.id, ["WS-0007"])
            by_ip = await store._evidence_inventory_rows(session, org.id, ["10.0.0.7"])
            none = await store._evidence_inventory_rows(session, org.id, ["ghost-1"])
            # #5387 review: the identity evidence of #3509, a MAC or an external reference.
            by_mac = await store._evidence_inventory_rows(session, org.id, [], macs=["aa:bb:cc:00:11:22"])
            by_ref = await store._evidence_inventory_rows(session, org.id, [], references=["edr-5"])
    assert [a.name for a in by_name] == ["WS-0042"]
    assert [a.name for a in by_host] == ["Workstation 7"]
    assert [a.name for a in by_ip] == ["Workstation 7"]
    assert none == []
    assert [a.name for a in by_mac] == ["Laptop 5"]
    assert [a.name for a in by_ref] == ["Laptop 5"]
