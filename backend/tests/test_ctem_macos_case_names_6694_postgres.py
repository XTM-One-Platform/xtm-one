# SPDX-License-Identifier: Apache-2.0

"""#6694 on PostgreSQL: an inventory row stored as apple / mac_os is read for a case labelled macOS."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

import pytest

import app.models  # noqa: F401 - registers every mapper on Base.metadata
from app.models.organization import Organization
from app.models.organization_asset import OrganizationAsset, OrganizationAssetSoftware
from app.services.ctem.assets import inventory_rows, product_keys
from tests.scratch_database import ALL_TABLES, scratch_database

pytestmark = pytest.mark.integration

SEEN = datetime(2026, 12, 20, 8, 0, tzinfo=UTC)


async def test_every_stored_name_of_macos_is_read_for_every_label() -> None:
    async with (
        scratch_database("macosnames6694", tables=ALL_TABLES, extensions=("vector",)) as db,
        db.sessions() as session,
    ):
        org = Organization(id=uuid.uuid4(), name="Org", role="primary")
        session.add(org)
        await session.flush()
        for name, vendor, product, version in (
            ("mac-1", "apple", "mac_os", "26.5.2"),
            ("mac-2", "Apple", "macOS", "27.1"),
            ("srv-1", "apple", "macos_server", "5.12"),
            ("pc-1", "google", "chrome", "150.0.1"),
        ):
            asset = OrganizationAsset(organization_id=org.id, canonical_key=name, name=name, name_key=name)
            session.add(asset)
            await session.flush()
            session.add(
                OrganizationAssetSoftware(
                    organization_id=org.id,
                    asset_id=asset.id,
                    vendor=vendor,
                    product=product,
                    product_key=product.lower(),
                    version=version,
                    sources=["defender"],
                    last_seen_at=SEEN,
                )
            )
        await session.flush()

        for label in ("macOS", "mac_os", "Apple Mac Os"):
            for names in (None, ["mac-1", "mac-2", "srv-1", "pc-1"]):
                rows = await inventory_rows.read_asset_rows(session, org.id, product_keys.product_keys(label), names)
                kept = {r["name"] for r in rows if inventory_rows.matches_case(label, r["vendor"], r["product"])}
                assert kept == {"mac-1", "mac-2"}, (label, names)
