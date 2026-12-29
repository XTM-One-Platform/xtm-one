# SPDX-License-Identifier: Apache-2.0

"""#6607 on PostgreSQL: the products an owed version recheck reads from the inventory, and the signals it goes on with."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

import app.models  # noqa: F401 - registers every mapper on Base.metadata
from app.models.ctem_signal import CtemSignal
from app.models.organization import Organization
from app.models.organization_asset import OrganizationAsset, OrganizationAssetSoftware, OrganizationAssetSource
from app.services.ctem.scoping import scope_gate_store as store
from tests.scratch_database import ALL_TABLES, scratch_database

pytestmark = pytest.mark.integration

START = datetime(2026, 12, 20, 8, 0, tzinfo=UTC)


def _signal(org: uuid.UUID, key: str, updated: datetime, attempted: datetime | None) -> CtemSignal:
    return CtemSignal(
        organization_id=org,
        trigger_path="new_vulnerability",
        lens="world",
        source_provider="opencti",
        subject_kind="vulnerability",
        subject_ref=key,
        dedupe_key=key,
        evidence={"stix_type": "vulnerability"},
        state="to_validate",
        decision={"reason_code": "version_not_verified", "reconcile": {"software_refs": ["Google Chrome"]}},
        recorded_via="listener",
        recorded_by="system",
        first_seen_at=START,
        last_seen_at=START,
        observed_at=START,
        created_at=START,
        updated_at=updated,
        gate_attempted_at=attempted,
        seen_count=1,
    )


async def test_the_stored_products_and_the_signals_an_owed_recheck_goes_on_with(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with (
        scratch_database("inventoryowed6607", tables=ALL_TABLES, extensions=("vector",)) as db,
        db.sessions() as session,
    ):
        org = Organization(id=uuid.uuid4(), name="Org", role="primary")
        session.add(org)
        await session.flush()
        asset = OrganizationAsset(organization_id=org.id, canonical_key="a", name="a", name_key="a")
        session.add(asset)
        await session.flush()
        for product, version, sources in (
            ("Google Chrome", "unknown", ["intune"]),
            ("Google Chrome", "131.0", ["defender", "intune"]),
            ("Zoom Workplace", "Unknown", ["intune"]),
            ("Mozilla Firefox", "133.0", ["defender"]),
        ):
            session.add(
                OrganizationAssetSoftware(
                    organization_id=org.id,
                    asset_id=asset.id,
                    product=product,
                    product_key=product.lower(),
                    version=version,
                    sources=sources,
                )
            )
        for source, external_id, fields in (
            ("intune", "mac-1", {"os_family": "macOS", "os_version": "26.5.2"}),
            ("intune", "mac-2", {"os_family": "macOS"}),
            ("intune", "phone", {"os_family": "iOS", "os_version": ""}),
            ("intune", "bare", {"hostname": "bare"}),
            ("defender", "pc-1", {"os_family": "Windows", "os_version": "10.0.26100"}),
        ):
            session.add(
                OrganizationAssetSource(
                    organization_id=org.id, asset_id=asset.id, source=source, external_id=external_id, fields=fields
                )
            )
        hour = timedelta(hours=1)
        since, until = START + 5 * hour, START + 9 * hour
        session.add_all(
            [
                _signal(org.id, "read", START, START),
                _signal(org.id, "next", START + 2 * hour, START + 2 * hour),
                # Decided by the owed recheck's earlier run.
                _signal(org.id, "decided", START + 6 * hour, START + 6 * hour),
                # Sighted again since, never decided again.
                _signal(org.id, "sighted", START + 7 * hour, START + hour),
                # Written by the run that goes on.
                _signal(org.id, "this-run", START + 10 * hour, START + hour),
            ]
        )
        await session.flush()

        assert await store.stored_products(session, organization_id=org.id, source="intune") == (
            ["Google Chrome", "macOS"],
            ["Google Chrome", "Zoom Workplace", "iOS", "macOS"],
        )
        assert await store.stored_products(session, organization_id=org.id, source="tanium") == ([], [])

        taken: list[str] = []

        async def prepare(*_a: Any, **_kw: Any) -> None:
            return None

        async def decide(_db: Any, rows: list[Any], **_kw: Any) -> dict[str, int]:
            taken.extend(row.subject_ref for row in rows)
            return {"to_validate": len(rows)}

        monkeypatch.setattr(store, "prepare_cve_reads", prepare)
        monkeypatch.setattr(store, "_decide_again", decide)
        matcher = store.VersionRecheckMatcher(["Google Chrome"])
        matcher.after = (START + hour, uuid.UUID(int=0))
        await store.recheck_version_unverified(
            session,
            organization_id=org.id,
            products=matcher.products,
            since=since,
            until=until,
            matcher=matcher,
        )
        assert taken == ["next", "sighted"]
        assert matcher.exhausted is True and matcher.unfinished is False
