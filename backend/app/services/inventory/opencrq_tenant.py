# SPDX-License-Identifier: Apache-2.0

"""The OpenCRQ tenant the inventory's OpenCRQ records live in, which the page of a record needs (#4659)."""

from __future__ import annotations

import logging

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.organization_profile import OrganizationContextSync

logger = logging.getLogger(__name__)

SOURCE = "opencrq"


async def record_tenant(db: AsyncSession, user_id: str) -> str:
    """The OpenCRQ tenant the inventory's OpenCRQ records live in, or ``""`` when none is known.

    The tenant the OpenCRQ syncs name (``filters.tenant_id``) when they name exactly one; else
    the sole tenant the OpenCRQ connection of *user_id* reaches. Several tenants, no connection
    or a read that fails: ``""`` (no link), never a guess and never an error on the asset page.
    """
    filters = (
        (await db.execute(select(OrganizationContextSync.filters).where(OrganizationContextSync.source == SOURCE)))
        .scalars()
        .all()
    )
    named = {str((f or {}).get("tenant_id") or "").strip() for f in filters} - {""}
    if len(named) == 1:
        return named.pop()
    if named:
        return ""
    try:
        from app.integrations.providers.opencrq._common import _resolve_tenant
        from app.services.inventory.opencrq_primary_assets import _opencrq_connection

        connection = await _opencrq_connection(db, user_id)
        if isinstance(connection, str):
            return ""
        base_url, headers = connection
        tenant, err = await _resolve_tenant(base_url, headers, "")
    except Exception as exc:  # the asset page never fails on a link
        logger.info("Asset links: OpenCRQ tenant unreadable: %s", exc)
        return ""
    return "" if err else str(tenant or "").strip()
