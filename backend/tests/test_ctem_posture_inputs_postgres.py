"""The CTEM posture inputs stamp read from PostgreSQL: the records and the profile (acceptance 1 to 3)."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

import app.models  # noqa: F401 - registers every mapper on Base.metadata
from app.models.organization import Organization
from app.models.organization_profile import OrganizationProfileRecord
from app.services.ctem.reporting import posture_inputs as inputs
from app.services.inventory import asset_records as records
from tests.scratch_database import ALL_TABLES, scratch_database

pytestmark = pytest.mark.integration


@asynccontextmanager
async def _database() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    async with scratch_database("postureinputs", tables=ALL_TABLES, extensions=("vector",)) as db:
        yield db.sessions


ASSET = {"name": "web-01", "category": "host", "internet_facing": "no", "source": "intune", "external_id": "d-1"}


async def _version(session: AsyncSession, org: uuid.UUID, version: int, **profile: Any) -> None:
    # One profile row per organization since #5187: a later save rewrites it at the next revision.
    row = (
        await session.execute(select(OrganizationProfileRecord).where(OrganizationProfileRecord.organization_id == org))
    ).scalar_one_or_none()
    if row is None:
        row = OrganizationProfileRecord(organization_id=org, source="form")
        session.add(row)
    row.revision = version
    row.profile = profile
    await session.commit()


async def test_a_save_outside_the_inputs_keeps_the_stamp_and_an_asset_change_moves_it() -> None:
    async with _database() as sessions, sessions() as session:
        org = Organization(id=uuid.uuid4(), name="A", role="primary", relationship=None)
        session.add(org)
        await session.flush()
        await _version(session, org.id, 1, assets_exposure=[ASSET], owned_domains=["a.example"])
        assert await records.ensure_records(session) == org.id
        await session.commit()
        first = await inputs.posture_inputs_stamp(session)
        assert first is not None and first.startswith(f"{org.id}:")

        # Two saves of Owned domains and a description: new versions, same stamp.
        await _version(session, org.id, 2, owned_domains=["a.example", "b.example"])
        await _version(session, org.id, 3, owned_domains=["b.example"], description="changed")
        assert await inputs.posture_inputs_stamp(session) == first

        # A record the build reads: the stamp moves.
        await records.create_record(
            session, org.id, {"name": "db-01", "category": "host", "internet_facing": "yes"}, origin="form", actor="u"
        )
        await session.commit()
        assert await inputs.posture_inputs_stamp(session) != first


async def test_the_stamp_reads_only_the_capped_page_the_build_reads(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services.organization import profile as org_context

    async with _database() as sessions, sessions() as session:
        org = Organization(id=uuid.uuid4(), name="A", role="primary", relationship=None)
        session.add(org)
        await session.flush()
        await _version(session, org.id, 1, assets_exposure=[ASSET])
        assert await records.ensure_records(session) == org.id
        await session.commit()
        monkeypatch.setattr(org_context, "PROFILE_ASSET_CAP", 1)
        first = await inputs.posture_inputs_stamp(session)

        # A record ordered after the cap (name_key, id): the build never reads it, the stamp stays.
        await records.create_record(
            session, org.id, {"name": "zz-01", "category": "host", "internet_facing": "yes"}, origin="form", actor="u"
        )
        await session.commit()
        assert await inputs.posture_inputs_stamp(session) == first

        # A record ordered inside the cap replaces the page the build reads: the stamp moves.
        await records.create_record(
            session, org.id, {"name": "aa-01", "category": "host", "internet_facing": "yes"}, origin="form", actor="u"
        )
        await session.commit()
        assert await inputs.posture_inputs_stamp(session) != first
