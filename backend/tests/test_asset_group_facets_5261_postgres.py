"""The Asset groups tab's filter panel on PostgreSQL (#5261): each facet counts its values given the other picks.

Source (an empty one reads ``manual``), environment and exposure (none stored reads ``unknown``); a facet ignores its
own pick (any of its values) and applies the others (all of them), and the list takes the same filters. No owner facet:
the tab's Owner column shows the owner set on the group (#5310), never the synced ``fields.owner`` text.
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
from app.models.organization_asset_record import OrganizationAssetGroup
from app.services.inventory import asset_records as records
from tests.scratch_database import ALL_TABLES, scratch_database

pytestmark = pytest.mark.integration


@asynccontextmanager
async def _database() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    async with scratch_database("groupfacets5261", tables=ALL_TABLES, extensions=("vector",)) as db:
        yield db.sessions


def _group(org: uuid.UUID, name: str, source: str, **fields: Any) -> OrganizationAssetGroup:
    return OrganizationAssetGroup(
        organization_id=org, source=source, external_id=name, name=name, name_key=name.lower(), fields=fields
    )


def _counts(facets: dict[str, list[dict[str, Any]]]) -> dict[str, dict[str, int]]:
    return {name: {f["value"]: f["count"] for f in values} for name, values in facets.items()}


async def test_the_group_facets_count_each_value_given_the_other_picks() -> None:
    async with _database() as sessions, sessions() as session:
        org = Organization(id=uuid.uuid4(), name="A", role="primary", relationship=None)
        session.add(org)
        await session.flush()
        session.add_all(
            [
                _group(org.id, "DMZ", "", environment="production", internet_facing="yes", owner="Network"),
                _group(org.id, "Lab", "manual", environment="development", owner="Network"),
                _group(org.id, "Servers", "intune", environment="production", internet_facing="no", owner="IT"),
            ]
        )
        await session.commit()
        every = _counts(await records.group_facets(session, org.id))
        production = _counts(await records.group_facets(session, org.id, filters={"environment": ["production"]}))
        unknown = await records.groups_out(session, org.id, filters={"internet_facing": ["unknown"]})
        hand = await records.groups_out(session, org.id, filters={"source": ["manual"]})
        by_synced_owner = await records.groups_out(session, org.id, filters={"owner": ["Network"]})

    assert list(every) == list(records.GROUP_FACET_FIELDS)
    assert every["source"] == {"manual": 2, "intune": 1}
    assert every["internet_facing"] == {"yes": 1, "no": 1, "unknown": 1}
    # The synced owner text is neither a facet nor a filter: the column never shows it.
    assert "owner" not in every
    assert len(by_synced_owner) == 3
    # The environment facet ignores its own pick; the others apply it.
    assert production["environment"] == every["environment"]
    assert production["source"] == {"manual": 1, "intune": 1}
    assert [g["external_id"] for g in unknown] == ["Lab"]
    assert sorted(g["external_id"] for g in hand) == ["DMZ", "Lab"]
