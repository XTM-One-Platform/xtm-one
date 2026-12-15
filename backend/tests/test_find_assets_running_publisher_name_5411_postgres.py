# SPDX-License-Identifier: Apache-2.0
"""#5411 on PostgreSQL: a software is found by its full name and by its short product alike.

Defender stores Google Chrome as vendor ``google`` product ``chrome`` (shown ``Google Chrome``);
another source stores product ``google chrome``. ``find_assets_running`` by ``Google Chrome`` and
by ``chrome`` answer the same hosts, the hosts ``get_software`` lists for the record.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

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

#: (asset, vendor, product, shown name, version) installs of the fixture.
_INSTALLS = [
    ("win-old", "Google", "chrome", "Google Chrome", "147.0.7727.56"),
    ("mac", "Google LLC", "Google Chrome", "Google Chrome", "154.0.8037.97"),
    ("tb", "Mozilla", "Mozilla Thunderbird", "Mozilla Thunderbird", "115.10.1"),
    ("tb-esr", "Mozilla", "Mozilla Thunderbird ESR", "Mozilla Thunderbird ESR", "115.9.0"),
    ("linux", "Google", "Google Chrome for Linux", "Google Chrome for Linux", "152.0.7977.75"),
    ("mac-keyed", "google", "chrome_for_mac", "chrome_for_mac", "150.0.7800.10"),
    ("llm", "litellm", "litellm", "litellm", "1.40.0"),
    ("llm-mac", "litellm", "litellm_for_mac", "litellm_for_mac", "1.40.0"),
    ("llm-linux", "litellm", "litellm_for_linux", "litellm_for_linux", "1.40.0"),
]

#: Every Chrome host of the fixture, whatever form its record takes.
_CHROME = {"win-old", "mac", "linux", "mac-keyed"}

_BOUND = "157.0.8103.50"


@asynccontextmanager
async def _database() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    async with scratch_database("findpublisher5411", tables=ALL_TABLES, extensions=("vector",)) as db:
        yield db.sessions


def _key(value: str) -> str:
    return " ".join(value.split()).casefold()


async def _inventory(session: AsyncSession) -> dict[str, Any]:
    org = Organization(id=uuid.uuid4(), name="A", role="primary", relationship=None)
    session.add(org)
    await session.flush()
    software: dict[str, uuid.UUID] = {}
    for asset, vendor, product, shown, version in _INSTALLS:
        asset_id, version_id = uuid.uuid4(), uuid.uuid4()
        software[asset] = uuid.uuid4()
        session.add(
            OrganizationAsset(
                id=asset_id, organization_id=org.id, canonical_key=asset, name=asset, name_key=asset, fields={}
            )
        )
        await session.flush()
        await session.execute(
            insert(OrganizationSoftware),
            [
                {
                    "id": software[asset],
                    "organization_id": org.id,
                    "vendor": vendor,
                    "vendor_key": _key(vendor),
                    "product": product,
                    "product_key": _key(product),
                    "name": shown,
                    "name_key": _key(shown),
                    "software_type": "application",
                }
            ],
        )
        await session.execute(
            insert(OrganizationSoftwareVersion),
            [{"id": version_id, "organization_id": org.id, "software_id": software[asset], "version": version}],
        )
        await session.execute(
            insert(OrganizationAssetSoftware),
            [
                {
                    "organization_id": org.id,
                    "asset_id": asset_id,
                    "vendor": vendor,
                    "vendor_key": _key(vendor),
                    "product": product,
                    "product_key": _key(product),
                    "version": version,
                    "software_version_id": version_id,
                }
            ],
        )
    await session.commit()
    return {"org": org.id, "software": software}


def _names(answer: dict[str, Any]) -> set[str]:
    return {item["asset_name"] for item in answer["items"]}


async def test_the_full_name_and_the_short_product_answer_the_same_hosts() -> None:
    async with _database() as sessions, sessions() as session:
        world = await _inventory(session)
        org = world["org"]
        answers = {
            product: await q.find_assets_running(session, org, product=product, max_version=_BOUND)
            for product in ("Google Chrome", "google chrome", "chrome", "Chrome")
        }
        for product, found in answers.items():
            assert _names(found) == _CHROME, product
            assert set(found["products_matched"]) == {"Google Chrome", "Google Chrome for Linux", "chrome_for_mac"}, (
                product
            )
            assert found["versions_matched"] == 4, product


async def test_a_platform_suffix_is_the_same_product() -> None:
    async with _database() as sessions, sessions() as session:
        world = await _inventory(session)
        found = await q.find_assets_running(
            session, world["org"], vendor="litellm", product="litellm", max_version="2.0"
        )
        assert _names(found) == {"llm", "llm-mac", "llm-linux"}
        assert set(found["products_matched"]) == {"litellm", "litellm_for_mac", "litellm_for_linux"}


async def test_the_shown_name_reads_the_record_get_software_resolves() -> None:
    async with _database() as sessions, sessions() as session:
        world = await _inventory(session)
        org = world["org"]
        # get_software's resolution: the record whose shown name or product is the name.
        resolved = await q._resolve_software(session, org, "chrome")
        assert resolved == world["software"]["win-old"]
        named = await q._software_named(session, org, "Google Chrome", "")
        assert {sid for sid, _name in named} == {world["software"][host] for host in _CHROME}


async def test_an_edition_stays_another_product() -> None:
    async with _database() as sessions, sessions() as session:
        world = await _inventory(session)
        found = await q.find_assets_running(session, world["org"], product="Mozilla Thunderbird")
        assert _names(found) == {"tb"}
        assert found["products_matched"] == ["Mozilla Thunderbird"]
