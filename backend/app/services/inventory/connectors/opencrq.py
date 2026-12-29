# SPDX-License-Identifier: Apache-2.0

"""OpenCRQ as an inventory source: its primary assets, and its supporting assets as assets (#1591, #4193, #6761)."""

from __future__ import annotations

import logging
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import release_db_connection_before_loop
from app.core.failures import failure
from app.integrations.providers.opencrq import primary_assets, supporting_assets
from app.services.inventory.connectors.reading import (
    FilterOptions,
    ReadResult,
    SourceReader,
    SourceStatus,
    option,
    taxonomy_options,
)
from app.services.organization.profile import AssetEntry

logger = logging.getLogger(__name__)


async def pushed_primary_asset_ids(db: AsyncSession) -> set[str]:
    """The OpenCRQ primary assets the outbound primary-asset syncs created (#5263): XTM One's, never imported."""
    from sqlalchemy import select

    from app.models.organization_profile import OrganizationContextSync

    rows = await db.execute(
        select(OrganizationContextSync.outbound_ids).where(
            OrganizationContextSync.section == "primary_assets",
            OrganizationContextSync.source == "opencrq",
            OrganizationContextSync.direction == "outbound",
        )
    )
    return {str(i) for ids in rows.scalars() for i in (ids or {}).values() if i}


async def _read_opencrq(db: AsyncSession, user_id: str, filters: dict[str, Any]) -> ReadResult:
    """OpenCRQ PRIMARY assets as profile primary asset rows (#1591), every organization of the tenant.

    ``min_criticality`` (empty: every primary asset) drops a primary asset whose
    rated security needs all fall below it. The ids of the tenant's supporting
    assets go in ``superseded``: rows an older build imported from them
    (the wrong layer, before #1591) are removed by the import.
    """
    from app.integrations.providers.opencrq._common import _resolve_tenant
    from app.services.inventory.opencrq_primary_assets import _list_assets, _list_primary_assets, _opencrq_connection

    connection = await _opencrq_connection(db, user_id)
    if isinstance(connection, str):
        return ReadResult(error=failure(f"OpenCRQ: {connection}", connection))
    base_url, headers = connection
    await release_db_connection_before_loop(db)  # never kept across the source's calls (#7308)
    tenant, err = await _resolve_tenant(base_url, headers, str(filters.get("tenant_id") or ""))
    if err:
        return ReadResult(error=failure(f"OpenCRQ: {err}", err))
    primary, err = await _list_primary_assets(base_url, headers, tenant or "")
    if err:
        return ReadResult(error=failure(f"OpenCRQ: {err}", err))
    level = str(filters.get("min_criticality") or "")
    # #5263: a primary asset an outbound sync created is XTM One's own row, never read back (no echo loop).
    pushed = await pushed_primary_asset_ids(db)
    await release_db_connection_before_loop(db)
    rows = [
        j
        for j in (primary_assets.opencrq_primary_asset(a, level) for a in primary if str(a.get("id")) not in pushed)
        if j
    ]
    rows.sort(key=lambda j: ("critical", "high", "medium", "low").index(j.criticality))
    supporting, err = await _list_assets(base_url, headers, tenant or "")
    superseded = set() if err else {str(a.get("id")) for a in supporting if a.get("id")}
    return ReadResult(rows=rows, total=len(rows), superseded=superseded)


async def _read_opencrq_assets(db: AsyncSession, user_id: str, filters: dict[str, Any]) -> ReadResult:
    """OpenCRQ SUPPORTING assets as inventory asset rows (#4193): their criticality, exposure and identity keys."""
    from app.integrations.providers.opencrq._common import _resolve_tenant
    from app.services.inventory.opencrq_primary_assets import _opencrq_connection

    connection = await _opencrq_connection(db, user_id)
    if isinstance(connection, str):
        return ReadResult(error=failure(f"OpenCRQ: {connection}", connection))
    base_url, headers = connection
    await release_db_connection_before_loop(db)  # never kept across the source's calls (#7308)
    tenant, err = await _resolve_tenant(base_url, headers, str(filters.get("tenant_id") or ""))
    if err:
        return ReadResult(error=failure(f"OpenCRQ: {err}", err))
    read = await supporting_assets.read_assets(base_url, headers, tenant or "", filters)
    result = ReadResult(
        total=read.total,
        truncated=read.truncated,
        error=failure(f"OpenCRQ: {read.error}", read.error) if read.error else None,
    )
    if read.error:
        return result
    for row in read.rows:
        try:
            result.rows.append(AssetEntry.model_validate(row))
        except ValueError as exc:  # one bad supporting asset never stops the others
            logger.info("Organization import: opencrq supporting asset %s refused: %s", row.get("external_id"), exc)
    return result


async def _opencrq_options(db: AsyncSession, user_id: str, *, targets: bool = False) -> FilterOptions:
    """OpenCRQ's levels and tenants; with *targets*, the organizations and business value categories of
    the default tenant a primary-asset push writes into (#5263), unavailable when the tenant is not one."""
    from app.integrations.providers.opencrq._common import _resolve_tenant
    from app.services.inventory.opencrq_primary_assets import _opencrq_connection

    result = FilterOptions(options={"min_criticality": [option(level) for level in primary_assets.OPENCRQ_LEVELS]})
    connection = await _opencrq_connection(db, user_id)
    if isinstance(connection, str):
        result.unavailable["tenant_id"] = "not_connected"
        if targets:
            result.unavailable.update(dict.fromkeys(primary_assets.OPENCRQ_PRIMARY_ASSET_TARGETS, "not_connected"))
        return result
    base_url, headers = connection
    tenants, err = await primary_assets.read_tenants(base_url, headers)
    if err:
        logger.warning("Organization import: OpenCRQ tenants unreadable: %s", err)
        result.unavailable["tenant_id"] = "unreadable"
        if targets:
            result.unavailable.update(dict.fromkeys(primary_assets.OPENCRQ_PRIMARY_ASSET_TARGETS, "unreadable"))
        return result
    result.options["tenant_id"] = [option(t["id"], t.get("name")) for t in (tenants or []) if t.get("id")]
    if not targets:
        return result
    tenant, err = await _resolve_tenant(base_url, headers, "")
    for key in primary_assets.OPENCRQ_PRIMARY_ASSET_TARGETS:
        items, err_items = (
            (None, err) if err else await primary_assets.read_targets(base_url, headers, tenant or "", key)
        )
        if err_items:
            result.unavailable[key] = "unreadable"
            continue
        result.options[key] = [
            option(str(i["id"]), i.get("name")) for i in (items or []) if isinstance(i, dict) and i.get("id")
        ][:1000]
    return result


class _OpenCRQReader(SourceReader):
    async def status(self, db: AsyncSession, user_id: str, source: str) -> SourceStatus:
        from app.services.inventory.opencrq_primary_assets import _opencrq_connection

        connection = await _opencrq_connection(db, user_id)
        refused = connection if isinstance(connection, str) else ""
        return SourceStatus(source=source, available=not isinstance(connection, str), reason=refused)

    async def read(
        self, db: AsyncSession, user_id: str, source: str, section: str, filters: dict[str, Any], batch_type: str
    ) -> ReadResult:
        if section == "assets":
            return await _read_opencrq_assets(db, user_id, filters)
        return await _read_opencrq(db, user_id, filters)

    async def options(self, db: AsyncSession, user_id: str, source: str, section: str) -> FilterOptions:
        found = await _opencrq_options(db, user_id, targets=section == "primary_assets")
        if section == "assets":
            # #4193: OpenCRQ's taxonomy is the profile's own (lower-case ids).
            taxonomy = taxonomy_options(upper=False)
            found.options.update(category=taxonomy["category"], subcategory=taxonomy["subcategory"])
        return found


READER = _OpenCRQReader()
