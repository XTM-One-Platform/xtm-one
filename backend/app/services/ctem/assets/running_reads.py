# SPDX-License-Identifier: Apache-2.0

"""What runs on the assets of a case."""

from __future__ import annotations

import logging
import uuid
from collections.abc import Iterable

from sqlalchemy.ext.asyncio import AsyncSession

from app.services.ctem.assets import case_plan_reads as ctem_case_plan_reads

logger = logging.getLogger(__name__)


async def covered_products(
    db: AsyncSession, organization_id: uuid.UUID, labels: Iterable[str]
) -> tuple[dict[str, frozenset[str]], tuple[str, ...]]:
    """The stored product keys each label stands for, and their union."""
    from app.services.ctem.assets.inventory_rows import stored_keys_of
    from app.services.ctem.assets.product_keys import product_keys

    covered = {label: frozenset(await stored_keys_of(db, organization_id, product_keys(label))) for label in labels}
    return covered, tuple(sorted(frozenset().union(*covered.values())))


async def asset_rows(
    db: AsyncSession,
    organization_id: uuid.UUID,
    labels: Iterable[str],
    *,
    names: list[str] | None = None,
    family: str | None = None,
    case_id: uuid.UUID | None = None,
    readings: int = 1,
) -> dict[str, ctem_case_plan_reads.Rows]:
    """``inventory_rows.read_asset_rows`` of each of *labels*, one statement for all of them.

    *labels* share *family*. ``{}`` when the read reached its cap. Raises when the inventory cannot be read.
    """
    from app.services.ctem.assets import inventory_rows

    covered, stored = await covered_products(db, organization_id, labels)
    found = await inventory_rows.read_asset_rows(
        db, organization_id, (), names, family, case_id, readings=readings, stored=stored
    )
    if names is None and len(found) >= inventory_rows.MAX_INVENTORY_JOIN_ROWS:
        return {}
    return {label: [dict(row) for row in found if row["product_key"] in keys] for label, keys in covered.items()}


async def _systems(
    db: AsyncSession, organization_id: uuid.UUID, family: str, labels: list[str], case_id: uuid.UUID | None
) -> dict[str, ctem_case_plan_reads.OsRead]:
    from app.services.ctem.assets import inventory_rows

    covered, stored = await covered_products(db, organization_id, labels)
    counted, sources, manifests = await inventory_rows.read_rows(
        db, organization_id, (), family, case_id, stored=stored
    )
    assets = await inventory_rows.read_os_assets(db, organization_id, family)
    platforms = await inventory_rows.read_platforms(db, organization_id, (), stored=stored) if counted else {}
    return {
        label: ctem_case_plan_reads.OsRead(
            ([row for row in counted if row[1] in keys], sources, manifests), assets, platforms
        )
        for label, keys in covered.items()
    }


async def running(
    db: AsyncSession, organization_id: uuid.UUID, labels: Iterable[str], *, case_id: uuid.UUID | None
) -> ctem_case_plan_reads.PlanReads:
    """The rows ``ctem_case_versions.read_running_versions`` compares for each of *labels*, per family group.

    Never raises: a label whose group could not be read is left out.
    """
    out = ctem_case_plan_reads.PlanReads()
    for family, group in ctem_case_plan_reads.by_family(labels).items():
        try:
            async with db.begin_nested():
                if family is None:
                    out.newest.update(await asset_rows(db, organization_id, group, case_id=case_id))
                else:
                    out.systems.update(await _systems(db, organization_id, family, group, case_id))
        except Exception:  # each label then reads its own rows
            logger.info("CTEM patch case products not read together", exc_info=True)
    return out
