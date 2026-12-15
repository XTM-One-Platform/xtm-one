# SPDX-License-Identifier: Apache-2.0
"""#4602 on PostgreSQL: an operating system held in ``os_family`` / ``os_version`` is found.

Endpoint and scanner imports write a host's operating system as asset fields, never as a
software row. ``find_assets_running(product="macOS")`` answered a silent 0; it now reads the
asset's ``os_family`` and compares ``os_version`` semantically, and a zero carries a warning.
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

#: (asset, os_family, os_version) hosts of the fixture, none with an OS software row.
_HOSTS = [
    ("mac-old", "macOS", "26.1"),
    ("mac-new", "macOS", "27.2.1 (26B131)"),
    ("mac-unknown", "macOS", "unknown"),
]


@asynccontextmanager
async def _database() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    async with scratch_database("findos4602", tables=ALL_TABLES, extensions=("vector",)) as db:
        yield db.sessions


def _field(value: str) -> dict[str, Any]:
    return {"value": value, "source": "fixture", "external_id": "", "candidates": []}


async def _inventory(session: AsyncSession) -> uuid.UUID:
    org = Organization(id=uuid.uuid4(), name="A", role="primary", relationship=None)
    session.add(org)
    await session.flush()
    for name, family, version in _HOSTS:
        session.add(
            OrganizationAsset(
                id=uuid.uuid4(),
                organization_id=org.id,
                canonical_key=name,
                name=name,
                name_key=name,
                fields={"os_family": _field(family), "os_version": _field(version), "criticality": _field("high")},
            )
        )
    # A software row whose name merely contains an OS word: never an OS match.
    asset_id, software_id, version_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    session.add(
        OrganizationAsset(
            id=asset_id, organization_id=org.id, canonical_key="term", name="term", name_key="term", fields={}
        )
    )
    await session.flush()
    await session.execute(
        insert(OrganizationSoftware),
        [
            {
                "id": software_id,
                "organization_id": org.id,
                "vendor": "Microsoft",
                "vendor_key": "microsoft",
                "product": "Windows Terminal",
                "product_key": "windows terminal",
                "name": "Windows Terminal",
                "name_key": "windows terminal",
                "software_type": "application",
            }
        ],
    )
    await session.execute(
        insert(OrganizationSoftwareVersion),
        [{"id": version_id, "organization_id": org.id, "software_id": software_id, "version": "1.21"}],
    )
    await session.execute(
        insert(OrganizationAssetSoftware),
        [
            {
                "organization_id": org.id,
                "asset_id": asset_id,
                "vendor": "Microsoft",
                "vendor_key": "microsoft",
                "product": "Windows Terminal",
                "product_key": "windows terminal",
                "version": "1.21",
                "software_version_id": version_id,
            }
        ],
    )
    await session.commit()
    return org.id


def _names(answer: dict[str, Any]) -> set[str]:
    return {item["asset_name"] for item in answer["items"]}


async def test_an_operating_system_is_found_on_the_assets_os_family() -> None:
    async with _database() as sessions, sessions() as session:
        org = await _inventory(session)

        every = await q.find_assets_running(session, org, product="macOS")
        assert every["total"] == 3 and _names(every) == {"mac-old", "mac-new", "mac-unknown"}
        assert every["operating_system"] == "macOS" and every["matched_on"] == "os_family"
        assert all(run["via"] == "os_version" for item in every["items"] for run in item["runs"])
        assert {item["criticality"] for item in every["items"]} == {"high"}

        ranged = await q.find_assets_running(session, org, product="macOS", min_version="27.0", max_version="27.3")
        assert ranged["total"] == 1 and _names(ranged) == {"mac-new"}
        assert ranged["uncomparable"] == ["unknown"]
        assert ranged["items"][0]["runs"][0]["version"] == "27.2.1 (26B131)"

        by_cpe = await q.find_assets_running(session, org, cpe="cpe:2.3:o:apple:macos", max_version="27.0")
        assert _names(by_cpe) == {"mac-old"}

        exact = await q.find_assets_running(session, org, product="Mac OS X", version="27.2.1")
        assert _names(exact) == {"mac-new"}


async def test_an_operating_system_nobody_runs_answers_a_warning_never_a_false_match() -> None:
    async with _database() as sessions, sessions() as session:
        org = await _inventory(session)

        windows = await q.find_assets_running(session, org, product="Windows")
        assert windows["total"] == 0 and windows["items"] == []
        assert "os_family" in windows["warning"] and windows["held_os_families"] == ["macOS"]
        assert "term" not in _names(windows) and windows["products_matched"] == []

        terminal = await q.find_assets_running(session, org, product="Windows Terminal")
        assert _names(terminal) == {"term"} and "operating_system" not in terminal


def test_the_operating_system_names_are_read_without_false_friends() -> None:
    assert q.operating_system_named("macOS") == "macOS"
    assert q.operating_system_named("Apple macOS 27") == "macOS"
    assert q.operating_system_named("mac_os_x") == "macOS"
    assert q.operating_system_named("", cpe="cpe:2.3:o:apple:macos:27.2:*:*:*:*:*:*:*") == "macOS"
    assert q.operating_system_named("", cpe="cpe:2.3:a:apple:safari") is None
    assert q.operating_system_named("Microsoft Windows") == "Windows"
    assert q.operating_system_named("Windows Terminal") is None
    assert q.operating_system_named("ios", vendor="Cisco") is None
    assert q.operating_system_named("iOS", vendor="Apple") == "iOS"
