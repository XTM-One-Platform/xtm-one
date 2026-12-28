# SPDX-License-Identifier: Apache-2.0
"""#4605 on PostgreSQL: an asset category no connected source inventories is said, never a bare 0.

An organization whose sources are endpoint, code and web only holds no network device: the
inventory tools answer that ``network_device`` is not inventoried (and which sources would
inventory it), so an appliance CVE is not read as "nobody is affected".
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
from app.models.organization_asset import OrganizationAsset, OrganizationAssetSource, OrganizationSoftware
from app.services.inventory import query as q
from app.services.organization.profile import ASSET_CATEGORIES
from tests.scratch_database import ALL_TABLES, scratch_database

pytestmark = pytest.mark.integration


@asynccontextmanager
async def _database() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    async with scratch_database("coverage4605", tables=ALL_TABLES, extensions=("vector",)) as db:
        yield db.sessions


def _field(value: str) -> dict[str, Any]:
    return {"value": value, "source": "fixture", "external_id": "", "candidates": []}


async def _inventory(session: AsyncSession, rows: list[tuple[str, str, str]]) -> uuid.UUID:
    """An organization with one asset per (name, category, source) row."""
    org = Organization(id=uuid.uuid4(), name="A", role="primary", relationship=None)
    session.add(org)
    await session.flush()
    for name, category, source in rows:
        asset = OrganizationAsset(
            id=uuid.uuid4(),
            organization_id=org.id,
            canonical_key=name,
            name=name,
            name_key=name,
            fields={"category": _field(category)},
        )
        session.add(asset)
        await session.flush()
        session.add(
            OrganizationAssetSource(
                organization_id=org.id, asset_id=asset.id, source=source, external_id=f"{source}-{name}"
            )
        )
    await session.commit()
    return org.id


#: Endpoint and code sources only: no network source.
_ENDPOINT_AND_CODE = [("laptop-1", "host", "intune"), ("repo-1", "source_code", "github")]


def test_every_category_of_the_taxonomy_has_a_coverage_entry() -> None:
    assert set(q.CATEGORY_SOURCES) == set(ASSET_CATEGORIES)
    assert {"runzero", "tenable"} <= set(q.CATEGORY_SOURCES["network_device"])


async def test_an_uncovered_category_answers_coverage_with_its_zero() -> None:
    async with _database() as sessions, sessions() as session:
        org = await _inventory(session, _ENDPOINT_AND_CODE)
        found = await q.search_assets(session, org, category=["network_device"])
        assert found["total"] == 0 and found["items"] == []
        [block] = found["coverage"]
        assert block["category"] == "network_device" and block["inventoried"] == 0
        assert block["covered_by"] == []
        assert {"runzero", "tenable"} <= set(block["sources_that_would"])
        assert q.COVERAGE_NOTE in block["note"]

        # A category the inventory holds answers no coverage block.
        hosts = await q.search_assets(session, org, category=["host"])
        assert hosts["total"] == 1 and "coverage" not in hosts


async def test_a_network_source_record_lifts_the_warning() -> None:
    async with _database() as sessions, sessions() as session:
        org = await _inventory(session, [*_ENDPOINT_AND_CODE, ("fw-1", "network_device", "runzero")])
        found = await q.search_assets(session, org, category=["network_device"])
        assert found["total"] == 1 and [a["name"] for a in found["items"]] == ["fw-1"]
        assert "coverage" not in found


async def test_group_by_category_lists_the_uncovered_categories() -> None:
    async with _database() as sessions, sessions() as session:
        org = await _inventory(session, _ENDPOINT_AND_CODE)
        counts = await q.aggregate_inventory(session, org, entity="assets", group_by="category")
        assert {b["value"]: b["count"] for b in counts["buckets"]} == {"host": 1, "source_code": 1}
        uncovered = {u["category"]: u for u in counts["uncovered"]}
        assert "network_device" in uncovered and "host" not in uncovered and "source_code" not in uncovered
        assert uncovered["network_device"]["covered_by"] == []
        assert "runzero" in uncovered["network_device"]["sources_that_would"]
        assert q.COVERAGE_NOTE in counts["coverage_note"]

        # Another field answers no coverage list.
        other = await q.aggregate_inventory(session, org, entity="assets", group_by="criticality")
        assert "uncovered" not in other


async def test_find_assets_running_names_the_categories_no_source_inventories() -> None:
    async with _database() as sessions, sessions() as session:
        org = await _inventory(session, _ENDPOINT_AND_CODE)
        found = await q.find_assets_running(session, org, vendor="Fortinet", product="FortiOS")
        assert found["total"] == 0 and found["products_matched"] == []
        coverage = found["coverage"]
        assert "network_device" in {u["category"] for u in coverage["uncovered"]}
        assert "host" not in {u["category"] for u in coverage["uncovered"]}
        assert q.COVERAGE_NOTE in coverage["note"]


async def test_a_software_search_that_finds_nothing_names_the_categories_no_source_inventories() -> None:
    """#7176: the same coverage as find_assets_running beside the hint, none on a search with a match."""
    async with _database() as sessions, sessions() as session:
        org = await _inventory(session, _ENDPOINT_AND_CODE)
        session.add(
            OrganizationSoftware(
                organization_id=org,
                name="Google Chrome",
                vendor="Google",
                product="Chrome",
                vendor_key="google",
                product_key="chrome",
            )
        )
        await session.commit()
        none = await q.search_software(session, org, query="fortios")
        assert none["total"] == 0 and none["items"] == []
        assert none["hint"] == q.NO_SOFTWARE_HINT
        uncovered = {u["category"] for u in none["coverage"]["uncovered"]}
        assert "network_device" in uncovered and not uncovered & {"host", "source_code"}
        running = await q.find_assets_running(session, org, product="fortios")
        assert none["coverage"] == running["coverage"]

        found = await q.search_software(session, org, query="chrome")
        assert found["total"] == 1 and "coverage" not in found and "hint" not in found


def test_a_connected_source_that_reports_none_is_named() -> None:
    block = q.coverage_entry("network_device", {"runzero", "intune"})
    assert block["covered_by"] == ["runzero"] and q.COVERAGE_NOTE in block["note"]
    nothing = q.coverage_entry("saas_application", set())
    assert nothing["sources_that_would"] == [] and "manual" in nothing["note"]
