# SPDX-License-Identifier: Apache-2.0
"""#4183 on PostgreSQL: ``find_assets_running`` with a version bound reads one reading as a case does.

One laptop reports Microsoft Edge twice in one sync (the Store row at 152, the Win32 row at 158): it
runs 158 and is not below 158.0.4370.50. A laptop with the Store row alone is. A laptop whose 158
row is of another date (another reading) keeps its 152 row inside the bound.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime

import app.models  # noqa: F401 - registers every mapper on Base.metadata
import pytest
from app.models.organization import Organization
from app.models.organization_asset import (OrganizationAsset,
                                           OrganizationAssetSoftware,
                                           OrganizationSoftware,
                                           OrganizationSoftwareVersion)
from app.services.inventory import query as q
from sqlalchemy import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from tests.scratch_database import ALL_TABLES, scratch_database

pytestmark = pytest.mark.integration

SYNC = datetime(2026, 12, 8, 5, 22, 5, tzinfo=UTC)
OLD = datetime(2026, 12, 1, tzinfo=UTC)

STORE = "Microsoft.MicrosoftEdge.Stable"
#: (asset, version, last_seen, raw_product) rows of Microsoft Edge: a Store registration carries
#: its package identity, an install its display name.
_INSTALLS = [
    ("both", "152.0.4191.53", SYNC, STORE),
    ("both", "158.0.4370.61", SYNC, "Microsoft Edge"),
    ("store-only", "152.0.4191.53", SYNC, STORE),
    ("two-dates", "152.0.4191.53", SYNC, STORE),
    ("two-dates", "158.0.4370.61", OLD, "Microsoft Edge"),
    ("side-by-side", "152.0.4191.53", SYNC, "Microsoft Edge"),
    ("side-by-side", "158.0.4370.61", SYNC, "Microsoft Edge"),
]


@asynccontextmanager
async def _database() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    async with scratch_database("findonereading4183", tables=ALL_TABLES, extensions=("vector",)) as db:
        yield db.sessions


async def test_a_bound_reads_the_highest_version_of_one_reading() -> None:
    async with _database() as sessions, sessions() as session:
        org = Organization(id=uuid.uuid4(), name="A", role="primary", relationship=None)
        session.add(org)
        await session.flush()
        software = uuid.uuid4()
        await session.execute(
            insert(OrganizationSoftware),
            [
                {
                    "id": software,
                    "organization_id": org.id,
                    "vendor": "Microsoft",
                    "vendor_key": "microsoft",
                    "product": "Microsoft Edge",
                    "product_key": "microsoft edge",
                    "name": "Microsoft Edge",
                    "name_key": "microsoft edge",
                    "software_type": "application",
                }
            ],
        )
        version_ids = {v: uuid.uuid4() for v in {v for _a, v, _s, _r in _INSTALLS}}
        await session.execute(
            insert(OrganizationSoftwareVersion),
            [
                {"id": i, "organization_id": org.id, "software_id": software, "version": v}
                for v, i in version_ids.items()
            ],
        )
        assets: dict[str, uuid.UUID] = {}
        for name in dict.fromkeys(a for a, _v, _s, _r in _INSTALLS):
            assets[name] = uuid.uuid4()
            session.add(
                OrganizationAsset(
                    id=assets[name], organization_id=org.id, canonical_key=name, name=name, name_key=name, fields={}
                )
            )
        await session.flush()
        await session.execute(
            insert(OrganizationAssetSoftware),
            [
                {
                    "organization_id": org.id,
                    "asset_id": assets[name],
                    "vendor": "Microsoft",
                    "vendor_key": "microsoft",
                    "product": "Microsoft Edge",
                    "product_key": "microsoft edge",
                    "version": version,
                    "software_version_id": version_ids[version],
                    "last_seen_at": seen,
                    "raw_product": raw,
                }
                for name, version, seen, raw in _INSTALLS
            ],
        )
        await session.commit()
        found = await q.find_assets_running(session, org.id, product="Microsoft Edge", max_version="158.0.4370.50")
        # The side-by-side 152 install is still exposed: only the Store registration is set aside.
        assert {item["asset_name"] for item in found["items"]} == {"store-only", "two-dates", "side-by-side"}
        assert found["total"] == 3
        every = await q.find_assets_running(session, org.id, product="Microsoft Edge")
        assert every["total"] == 4
