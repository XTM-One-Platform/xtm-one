# SPDX-License-Identifier: Apache-2.0
"""#6011 on PostgreSQL: a language package named like an operating system is never that system.

A code repository's SBOM lists the cargo crate ``windows`` 0.48.0. ``find_assets_running(product=
"Windows", max_version="6.2")`` matched the crate as "the system itself" (#4602 guard on the name
alone) and its 0.48.0 passed the bound, so the repository read as a Windows host below 6.2. An OS
query now leaves language packages out and never answers an asset of a category that holds no
system; the package-qualified name (``cargo:windows``) still finds the repository.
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
from tests.scratch_database import ALL_TABLES, scratch_database

pytestmark = pytest.mark.integration

#: (asset, category, package name, ecosystem, purl, version) code repositories of the fixture.
_REPOS = [
    ("rust-repo", "source_code", "windows", "cargo", "pkg:cargo/windows@0.48.0", "0.48.0"),
    ("node-repo", "source_code", "linux", "npm", "pkg:npm/linux@1.0.0", "1.0.0"),
]


@asynccontextmanager
async def _database() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    async with scratch_database("findpkg6011", tables=ALL_TABLES, extensions=("vector",)) as db:
        yield db.sessions


def _field(value: str) -> dict[str, Any]:
    return {"value": value, "source": "fixture", "external_id": "", "candidates": []}


async def _inventory(session: AsyncSession) -> uuid.UUID:
    org = Organization(id=uuid.uuid4(), name="A", role="primary", relationship=None)
    session.add(org)
    await session.flush()
    for name, family, version in (("win-host", "Windows", "6.1"), ("tux-host", "Linux", "5.10")):
        session.add(
            OrganizationAsset(
                id=uuid.uuid4(),
                organization_id=org.id,
                canonical_key=name,
                name=name,
                name_key=name,
                fields={"category": _field("host"), "os_family": _field(family), "os_version": _field(version)},
            )
        )
    for name, category, package, ecosystem, purl, version in _REPOS:
        asset_id, software_id, version_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
        session.add(
            OrganizationAsset(
                id=asset_id,
                organization_id=org.id,
                canonical_key=name,
                name=name,
                name_key=name,
                fields={"category": _field(category), "subcategory": _field("code_repository")},
            )
        )
        await session.flush()
        await session.execute(
            insert(OrganizationSoftware),
            [
                {
                    "id": software_id,
                    "organization_id": org.id,
                    "vendor": "",
                    "vendor_key": "",
                    "product": package,
                    "product_key": package,
                    "name": package,
                    "name_key": package,
                    "ecosystem": ecosystem,
                    "purl": purl.split("@", 1)[0],
                    "software_type": "library",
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
                    "vendor": "",
                    "vendor_key": "",
                    "product": package,
                    "product_key": package,
                    "version": version,
                    "purl": purl,
                    "software_version_id": version_id,
                }
            ],
        )
    await session.commit()
    return org.id


def _names(answer: dict[str, Any]) -> set[str]:
    return {item["asset_name"] for item in answer["items"]}


async def test_a_cargo_crate_named_windows_is_not_the_windows_of_a_host() -> None:
    async with _database() as sessions, sessions() as session:
        org = await _inventory(session)

        floor = await q.find_assets_running(session, org, product="Windows", max_version="6.2")
        assert _names(floor) == {"win-host"} and floor["total"] == 1
        assert floor["operating_system"] == "Windows" and floor["matched_on"] == "os_family"
        assert "windows" not in floor["products_matched"]

        crate = await q.find_assets_running(session, org, product="cargo:windows")
        assert _names(crate) == {"rust-repo"} and crate["products_matched"] == ["windows"]
        assert "operating_system" not in crate

        by_purl = await q.find_assets_running(session, org, product="pkg:cargo/windows", max_version="0.49")
        assert _names(by_purl) == {"rust-repo"}


async def test_an_npm_package_named_linux_is_not_the_linux_of_a_host() -> None:
    async with _database() as sessions, sessions() as session:
        org = await _inventory(session)

        linux = await q.find_assets_running(session, org, product="Linux")
        assert _names(linux) == {"tux-host"}
        assert linux["operating_system"] == "Linux" and linux["products_matched"] == []

        package = await q.find_assets_running(session, org, product="npm:linux")
        assert _names(package) == {"node-repo"}


def test_a_language_package_is_told_by_its_ecosystem_or_its_purl() -> None:
    assert q._language_package("cargo", "")
    assert q._language_package("", "pkg:npm/linux")
    assert q._language_package("", "pkg:cargo/windows@0.48.0")
    assert not q._language_package("", "")
    assert not q._language_package("", "pkg:deb/debian/linux-image")
    assert not q._language_package("", "cpe:2.3:o:microsoft:windows")
