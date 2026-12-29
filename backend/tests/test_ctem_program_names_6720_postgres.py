# SPDX-License-Identifier: Apache-2.0

"""#6720 on PostgreSQL: the rows of the other spelling are read by exact keys, a package under its own name only."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

import app.models  # noqa: F401 - registers every mapper on Base.metadata
from app.models.organization import Organization
from app.models.organization_asset import OrganizationAsset, OrganizationAssetSoftware
from app.services.ctem.assets import case_versions as versions
from app.services.ctem.assets import inventory_rows, product_keys
from app.services.inventory import software_store
from tests.scratch_database import ALL_TABLES, scratch_database

pytestmark = pytest.mark.integration

SEEN = datetime(2026, 12, 20, 8, 0, tzinfo=UTC)
ROWS: tuple[tuple[str, str, str, str, dict[str, str]], ...] = (
    ("lapt-1", "nodejs", "nodejs", "24.12.0.0", {}),
    ("lapt-2", "OpenJS", "Node.js", "24.22.1", {}),
    ("lapt-2", "nodejs", "nodejs", "18.15.0", {"bundled_in": "Visual Studio Build Tools"}),
    ("lapt-3", "google", "chrome", "150.0.1", {}),
    ("acme/web", "", "cross-env", "7.0.3", {"purl": "pkg:npm/cross-env@7.0.3"}),
    ("acme/api", "", "crossenv", "6.1.1", {"purl": "pkg:npm/crossenv@6.1.1"}),
)


async def test_the_reads_of_a_case_hold_every_spelling_of_a_program_and_one_of_a_package() -> None:
    async with (
        scratch_database("programnames6720", tables=ALL_TABLES, extensions=("vector",)) as db,
        db.sessions() as session,
    ):
        org = Organization(id=uuid.uuid4(), name="Org", role="primary")
        session.add(org)
        await session.flush()
        assets: dict[str, OrganizationAsset] = {}
        for name, vendor, product, version, more in ROWS:
            if name not in assets:
                assets[name] = OrganizationAsset(
                    organization_id=org.id, canonical_key=name, name=name, name_key=name.lower()
                )
                session.add(assets[name])
                await session.flush()
            session.add(
                OrganizationAssetSoftware(
                    organization_id=org.id,
                    asset_id=assets[name].id,
                    vendor=vendor,
                    vendor_key=vendor.lower(),
                    product=product,
                    product_key=product.lower(),
                    version=version,
                    sources=["defender"],
                    last_seen_at=SEEN,
                    **more,
                )
            )
        await session.flush()

        for label, expected in (
            ("Node.js", {("lapt-1", "24.12.0.0"), ("lapt-2", "24.22.1"), ("lapt-2", "18.15.0")}),
            ("cross-env", {("acme/web", "7.0.3")}),
        ):
            keys = product_keys.product_keys(label)
            rows = await inventory_rows.read_asset_rows(session, org.id, keys, None)
            assert {(r["name"], r["version"]) for r in rows if inventory_rows.row_matches(label, r)} == expected
            grouped, *_rest = await inventory_rows.read_rows(session, org.id, keys)
            counted = {
                version
                for _vk, _pk, version, vendor, product, _assets, package in grouped
                if inventory_rows.matches_case(label, vendor, product, package=package)
            }
            assert counted == {version for _name, version in expected}
            case = SimpleNamespace(
                id=uuid.uuid4(), organization_id=org.id, remediation_kind="upgrade", product_label=label
            )
            assert set(await versions.running_asset_names(session, case)) == {name for name, _version in expected}
        rows = await inventory_rows.read_asset_rows(session, org.id, product_keys.product_keys("Node.js"), ["lapt-2"])
        seen = inventory_rows.versions_on_assets(
            rows, product_label="Node.js", fixed_version="24.22.1", platform_neutral=True
        )["lapt-2"]
        assert seen["status"] == "below_fixed"
        assert seen["second_copy"]["where"] == "Visual Studio Build Tools"

        found = await software_store.stored_product_keys(session, org.id)
        assert inventory_rows.covered_keys(found, product_keys.product_keys("Node.js")) != ()
        counts = await versions.inventory_versions(session, org.id, ["Node.js", "cross-env"])
        assert set(counts["Node.js"]) == {"24.12.0.0", "24.22.1", "18.15.0"}
