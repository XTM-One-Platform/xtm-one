# SPDX-License-Identifier: Apache-2.0

"""#4148 on PostgreSQL: Store apps with a certificate publisher fold into the readable software, and a store
built before is renamed and merged by one upgrade rebuild, nothing lost."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import app.models  # noqa: F401 - registers every mapper on Base.metadata
import pytest
from app.models.organization import Organization
from app.models.organization_asset import (OrganizationAssetSoftware,
                                           OrganizationSoftware,
                                           OrganizationSoftwareVersion)
from app.models.organization_profile import OrganizationProfileRecord
from app.services.inventory import asset_store as store
from app.services.inventory import software_store as sw
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from tests.scratch_database import ALL_TABLES, scratch_database

pytestmark = pytest.mark.integration

MS_DN = "CN=Microsoft Corporation, O=Microsoft Corporation, L=Redmond, S=Washington, C=US"


def _host(n: int, source: str, software: list[dict[str, str]]) -> dict[str, Any]:
    return {
        "name": f"ws-{source}-{n:02d}",
        "category": "host",
        "source": source,
        "external_id": f"{source}-{n}",
        "software": software,
    }


ROWS = [
    _host(1, "intune", [{"vendor": MS_DN, "product": "Microsoft.MicrosoftEdge.Stable", "version": "131.0"}]),
    _host(2, "intune", [{"vendor": MS_DN, "product": "Microsoft.BingNews", "version": "4.55"}]),
    _host(3, "openaev", [{"vendor": "Microsoft Corporation", "product": "Microsoft Edge", "version": "130.0"}]),
]


@asynccontextmanager
async def _database() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    async with scratch_database("orgsoftware4148", tables=ALL_TABLES, extensions=("vector",)) as db:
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


async def _software(session: AsyncSession, org: uuid.UUID) -> list[OrganizationSoftware]:
    return list(
        (
            await session.execute(
                select(OrganizationSoftware)
                .where(OrganizationSoftware.organization_id == org)
                .order_by(OrganizationSoftware.product_key)
            )
        )
        .scalars()
        .all()
    )


async def test_a_store_app_and_its_win32_install_are_one_readable_software() -> None:
    async with _database() as sessions, sessions() as session:
        org = await _setup(session)
        records = await _software(session, org)
        installs = (await session.execute(select(OrganizationAssetSoftware))).scalars().all()
        probe = await sw.has_certificate_publisher_record(session, org)
    assert [(s.vendor_key, s.product_key, s.name) for s in records] == [
        ("microsoft", "microsoft bing news", "Microsoft Bing News"),
        ("microsoft", "microsoft edge", "Microsoft Edge"),
    ]
    assert not [i for i in installs if i.vendor.upper().startswith("CN=")]
    raw = {i.product: (i.raw_vendor, i.raw_product) for i in installs if i.raw_vendor}
    assert raw == {
        "Microsoft Edge": (MS_DN, "Microsoft.MicrosoftEdge.Stable"),
        "Microsoft Bing News": (MS_DN, "Microsoft.BingNews"),
    }
    assert all(i.software_version_id is not None for i in installs)
    assert not probe


async def test_a_store_built_before_is_renamed_and_its_twins_merge_with_their_versions_relinked() -> None:
    async with _database() as sessions, sessions() as session:
        org = await _setup(session)
        edge = next(s for s in await _software(session, org) if s.product_key == "microsoft edge")
        # What an older release stored: the installation and a twin record keyed by the certificate.
        for inst in (await session.execute(select(OrganizationAssetSoftware))).scalars():
            if inst.raw_vendor:
                inst.vendor, inst.vendor_key = inst.raw_vendor, inst.raw_vendor.casefold()
                inst.product, inst.product_key = inst.raw_product, inst.raw_product.casefold()
                inst.raw_vendor = inst.raw_product = ""
        twin = OrganizationSoftware(
            id=uuid.uuid4(),
            organization_id=org,
            vendor=MS_DN,
            product="Microsoft.MicrosoftEdge.Stable",
            vendor_key=MS_DN.casefold(),
            product_key="microsoft.microsoftedge.stable",
            name=f"{MS_DN} Microsoft.MicrosoftEdge.Stable",
            name_key="x",
            origin="synced",
            cpe_override="cpe:2.3:a:microsoft:edge_chromium:*:*:*:*:*:*:*:*",
        )
        session.add(twin)
        await session.flush()
        session.add(
            OrganizationSoftwareVersion(id=uuid.uuid4(), organization_id=org, software_id=twin.id, version="131.0")
        )
        await session.commit()
        assert await sw.has_certificate_publisher_record(session, org)
        assert await store.needs_upgrade_rebuild(session, org)
        assert await store.rebuild_if_needed(session, org)
        await session.commit()
        left = await _software(session, org)
        installs = (await session.execute(select(OrganizationAssetSoftware))).scalars().all()
        detail = await sw.get_software(session, org, edge.id)
        probe_after = await sw.has_certificate_publisher_record(session, org)
    assert [s.product_key for s in left] == ["microsoft bing news", "microsoft edge"]
    kept = next(s for s in left if s.product_key == "microsoft edge")
    assert kept.id == edge.id and kept.vendor_key == "microsoft"
    # The administrator's CPE override of the twin is never lost by the merge.
    assert kept.cpe_override == "cpe:2.3:a:microsoft:edge_chromium:*:*:*:*:*:*:*:*"
    assert not [i for i in installs if i.vendor_key.startswith("cn=")]
    assert all(i.software_version_id is not None for i in installs)
    assert detail is not None and detail["asset_count"] == 2
    assert not probe_after
