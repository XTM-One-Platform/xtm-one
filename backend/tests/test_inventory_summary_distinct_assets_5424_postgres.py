# SPDX-License-Identifier: Apache-2.0
"""#5424 on PostgreSQL: the inventory summary breakdowns count distinct assets, not source records.

One asset two sources hold has two records: ``asset_records.counts`` counts it twice (the record
facets), ``query.asset_breakdowns`` once, so every breakdown sums to the asset total and the
category breakdown equals ``aggregate_inventory(group_by="category")``.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

import app.models  # noqa: F401 - registers every mapper on Base.metadata
from app.models.organization import Organization
from app.models.organization_asset import OrganizationAsset
from app.models.organization_asset_record import OrganizationAssetRecord
from app.services.inventory import asset_records as records
from app.services.inventory import query as q
from tests.scratch_database import ALL_TABLES, scratch_database

pytestmark = pytest.mark.integration


@asynccontextmanager
async def _database() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    async with scratch_database("summary5424", tables=ALL_TABLES, extensions=("vector",)) as db:
        yield db.sessions


def _field(value: str) -> dict[str, Any]:
    return {"value": value, "source": "fixture", "external_id": "", "candidates": []}


#: (asset name, category, criticality, internet_facing, the sources holding a record of it).
_ROWS = [
    ("laptop-1", "host", "high", "no", ("intune", "defender")),
    ("laptop-2", "host", "medium", "no", ("intune",)),
    ("portal", "web_application", "high", "yes", ("tenable",)),
]


async def _inventory(session: AsyncSession) -> uuid.UUID:
    org = Organization(id=uuid.uuid4(), name="A", role="primary", relationship=None)
    session.add(org)
    await session.flush()
    for name, category, criticality, exposed, sources in _ROWS:
        asset = OrganizationAsset(
            id=uuid.uuid4(),
            organization_id=org.id,
            canonical_key=name,
            name=name,
            name_key=name,
            fields={
                "category": _field(category),
                "criticality": _field(criticality),
                "internet_facing": _field(exposed),
            },
        )
        session.add(asset)
        await session.flush()
        for source in sources:
            session.add(
                OrganizationAssetRecord(
                    organization_id=org.id,
                    source=source,
                    external_id=f"{source}-{name}",
                    asset_id=asset.id,
                    name=name,
                    name_key=name,
                    category=category,
                    criticality=criticality,
                    internet_facing=exposed,
                )
            )
    await session.commit()
    return org.id


async def test_the_breakdowns_sum_to_the_assets_and_match_aggregate_inventory() -> None:
    async with _database() as sessions, sessions() as session:
        org = await _inventory(session)
        facets = await records.counts(session, org)
        breakdowns = await q.asset_breakdowns(session, org)
        assets = len(_ROWS)

        # The record facets count laptop-1 twice: 4 records for 3 assets.
        assert facets["total"] == 4 and facets["category"] == {"host": 3, "web_application": 1}

        for field in q.SUMMARY_FIELDS:
            assert sum(breakdowns[field].values()) == assets, field
        assert breakdowns["category"] == {"host": 2, "web_application": 1}
        assert breakdowns["criticality"] == {"high": 2, "medium": 1}
        assert breakdowns["internet_facing"] == {"no": 2, "yes": 1}

        grouped = await q.aggregate_inventory(session, org, entity="assets", group_by="category")
        assert {b["value"]: b["count"] for b in grouped["buckets"]} == breakdowns["category"]
