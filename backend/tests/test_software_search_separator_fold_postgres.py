# SPDX-License-Identifier: Apache-2.0

"""#5408 on PostgreSQL: a software search folds ``_ - . /`` on both sides, escapes LIKE, and a zero carries a hint."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

import app.models  # noqa: F401 - registers every mapper on Base.metadata
from app.models.organization import Organization
from app.models.organization_profile import OrganizationProfileRecord
from app.services.inventory import asset_store as store
from app.services.inventory import query
from tests.scratch_database import ALL_TABLES, scratch_database

pytestmark = pytest.mark.integration


def _host(n: int, vendor: str, product: str, version: str) -> dict[str, Any]:
    return {
        "name": f"ws-{n:02d}",
        "category": "host",
        "source": "defender",
        "external_id": f"defender-{n}",
        "software": [{"vendor": vendor, "product": product, "version": version}],
    }


ROWS = [
    # What Microsoft Defender writes: the product in underscore form.
    *(_host(n, "microsoft", ".net_framework", f"4.8.{n}") for n in range(3)),
    _host(5, "", "abc", "1.0"),
    _host(6, "", "Agent", "2.0"),
]


@asynccontextmanager
async def _database() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    async with scratch_database("software5408", tables=ALL_TABLES, extensions=("vector",)) as db:
        yield db.sessions


async def _setup(session: AsyncSession) -> uuid.UUID:
    org = Organization(id=uuid.uuid4(), name="A", role="primary", relationship=None)
    session.add(org)
    await session.flush()
    session.add(
        OrganizationProfileRecord(organization_id=org.id, revision=1, profile={"assets_exposure": ROWS}, source="api")
    )
    await session.flush()
    await store.ensure_built(session)
    await session.commit()
    return org.id


@pytest.mark.parametrize(
    "text", [".NET Framework", "net framework", "microsoft .NET Framework", "net_framework", "NET-framework"]
)
async def test_a_defender_product_is_found_by_its_ordinary_name(text: str) -> None:
    async with _database() as sessions, sessions() as session:
        org = await _setup(session)
        found = await query.search_software(session, org, query=text, limit=5)
    assert found["total"] == 1, found
    assert found["items"][0]["vendor"] == "microsoft"
    assert found["items"][0]["product"] == ".net_framework"
    assert "hint" not in found


async def test_find_assets_running_reads_the_same_folded_name() -> None:
    async with _database() as sessions, sessions() as session:
        org = await _setup(session)
        running = await query.find_assets_running(session, org, product=".NET Framework", limit=50)
    assert running["total"] == 3


@pytest.mark.parametrize("text", ["a_c", "a%c"])
async def test_a_like_wildcard_typed_in_the_search_is_a_character(text: str) -> None:
    async with _database() as sessions, sessions() as session:
        org = await _setup(session)
        found = await query.search_software(session, org, query=text, limit=5)
    assert found["total"] == 0
    assert found["items"] == []


async def test_a_search_that_finds_nothing_says_the_zero_is_not_proof_of_absence() -> None:
    async with _database() as sessions, sessions() as session:
        org = await _setup(session)
        none = await query.search_software(session, org, query="Oracle Java SE", limit=5)
        every = await query.search_software(session, org, limit=5)
    assert none["total"] == 0
    assert none["hint"] == query.NO_SOFTWARE_HINT
    assert "find_assets_running" in none["hint"] and "get_software" in none["hint"]
    # Listing without a query is not a search: no hint on it.
    assert every["total"] == 3 and "hint" not in every
