# SPDX-License-Identifier: Apache-2.0
"""#5870 on PostgreSQL: records split by a ``version <x.y.z>`` in the name answer as one product.

A store built before the fold holds ``Ollama`` (macOS host A), ``Ollama version 0.40.21`` (Windows
host B) and ``Ollama version 0.40.22`` (Windows host C). ``find_assets_running(product="Ollama")``
answers the three hosts, and the Windows filter answers B and C with their versions.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import pytest
from sqlalchemy import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

import app.models  # noqa: F401 - registers every mapper on Base.metadata
from app.models.organization import Organization
from app.models.organization_asset import (
    OrganizationAsset,
    OrganizationAssetSoftware,
    OrganizationSoftware,
    OrganizationSoftwareVersion,
)
from app.services.inventory import query as q
from app.services.inventory import software_store
from tests.scratch_database import ALL_TABLES, scratch_database

pytestmark = pytest.mark.integration

#: (asset, os family, product, version) installs of the fixture, all of vendor ``Ollama``.
_INSTALLS = [
    ("host-a", "macos", "Ollama", "0.40.20"),
    ("host-b", "windows", "Ollama version 0.40.21", "0.40.21"),
    ("host-c", "windows", "Ollama version 0.40.22", "0.40.22"),
    ("host-d", "windows", "Ollama Desktop", "1.0.0"),
]


@asynccontextmanager
async def _database() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    async with scratch_database("findversion5870", tables=ALL_TABLES, extensions=("vector",)) as db:
        yield db.sessions


def _key(value: str) -> str:
    return " ".join(value.split()).casefold()


async def _inventory(session: AsyncSession) -> uuid.UUID:
    org = Organization(id=uuid.uuid4(), name="A", role="primary", relationship=None)
    session.add(org)
    await session.flush()
    for asset, os_family, product, version in _INSTALLS:
        asset_id, software_id, version_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
        session.add(
            OrganizationAsset(
                id=asset_id,
                organization_id=org.id,
                canonical_key=asset,
                name=asset,
                name_key=asset,
                fields={"os_family": os_family},
            )
        )
        await session.flush()
        await session.execute(
            insert(OrganizationSoftware),
            [
                {
                    "id": software_id,
                    "organization_id": org.id,
                    "vendor": "Ollama",
                    "vendor_key": "ollama",
                    "product": product,
                    "product_key": _key(product),
                    "name": product,
                    "name_key": _key(product),
                    "software_type": "application",
                }
            ],
        )
        await session.execute(
            insert(OrganizationSoftwareVersion),
            [{"id": version_id, "organization_id": org.id, "software_id": software_id, "version": version}],
        )
        await session.execute(
            insert(OrganizationAssetSoftware),
            [
                {
                    "organization_id": org.id,
                    "asset_id": asset_id,
                    "vendor": "Ollama",
                    "vendor_key": "ollama",
                    "product": product,
                    "product_key": _key(product),
                    "version": version,
                    "software_version_id": version_id,
                }
            ],
        )
    await session.commit()
    return org.id


def _names(answer: dict[str, Any]) -> set[str]:
    return {item["asset_name"] for item in answer["items"]}


async def test_the_split_records_answer_as_one_product() -> None:
    async with _database() as sessions, sessions() as session:
        org = await _inventory(session)
        found = await q.find_assets_running(session, org, product="Ollama")
        assert _names(found) == {"host-a", "host-b", "host-c"}
        assert set(found["products_matched"]) == {"Ollama", "Ollama version 0.40.21", "Ollama version 0.40.22"}


async def test_the_split_records_are_a_rebuild_to_merge() -> None:
    async with _database() as sessions, sessions() as session:
        org = await _inventory(session)
        assert await software_store.has_version_suffix_record(session, org)
