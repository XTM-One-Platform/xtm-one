# SPDX-License-Identifier: Apache-2.0

"""The page of an XTM One finding in OpenCRQ, when XTM One pushed it there (#5596, slice 3).

A findings destination to OpenCRQ (``exposure_distribution_opencrq``) keeps every finding it pushed in its
sync's ``outbound_ids`` under ``ev:<source>:<finding id>``. OpenCRQ answers the page of such a finding through
``xtm.lookup`` kind ``FINDING`` with the key ``xtm_one:<source>:<finding id>`` (OpenCRQ-Platform/opencrq#930),
read with the destination owner's OpenCRQ connection: links only, no fact.

:func:`opencrq_finding_url` gives that page, or ``None``: a finding never pushed, no connection, an OpenCRQ
that does not know the kind yet, any failed read. No link is better than a guessed one, and the finding page
never fails on it. Answers are kept a few minutes per finding, so a page reload does not call OpenCRQ again.
"""

from __future__ import annotations

import logging
import time
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

LOOKUP_PROCEDURE = "xtm.lookup"
#: Seconds an answer (a link or none) is kept per finding, and the most findings kept.
CACHE_SECONDS = 300
CACHE_SIZE = 512
_cache: dict[str, tuple[float, str | None]] = {}


def lookup_key(source: str, finding_id: str) -> str:
    """The key OpenCRQ files a pushed finding under (``source`` as :func:`source_name` writes it)."""
    return f"xtm_one:{source}:{finding_id}"


def first_url(result: Any) -> str | None:
    """The first safe ``object_url`` of a lookup answer, else ``None``."""
    from app.services.inventory.asset_links import safe_http_url

    for row in result if isinstance(result, list) else []:
        if isinstance(row, dict) and (url := safe_http_url(row.get("object_url"))):
            return url
    return None


def _remember(finding_id: str, url: str | None) -> str | None:
    if len(_cache) >= CACHE_SIZE:
        _cache.pop(next(iter(_cache)))
    _cache[finding_id] = (time.monotonic() + CACHE_SECONDS, url)
    return url


async def opencrq_finding_url(db: AsyncSession, finding: dict[str, Any]) -> str | None:
    """The page of *finding* (a :func:`exposure_findings.get_finding` row) in OpenCRQ, or ``None``."""
    from app.models.organization_profile import OrganizationContextSync
    from app.services.exposure_distribution_opencrq import (evidence_key,
                                                            source_name)
    from app.services.inventory.outbound import FINDINGS_SECTION

    finding_id = str(finding.get("id") or "")
    if not finding_id:
        return None
    held = _cache.get(finding_id)
    if held is not None and held[0] > time.monotonic():
        return held[1]
    source = source_name(str(finding.get("source_provider") or ""))
    sync = (
        (
            await db.execute(
                select(OrganizationContextSync)
                .where(
                    OrganizationContextSync.source == "opencrq",
                    OrganizationContextSync.section == FINDINGS_SECTION,
                    OrganizationContextSync.direction == "outbound",
                    OrganizationContextSync.outbound_ids.has_key(evidence_key(source, finding_id)),
                )
                .order_by(OrganizationContextSync.created_at)
                .limit(1)
            )
        )
        .scalars()
        .first()
    )
    if sync is None or sync.owner_user_id is None:
        return _remember(finding_id, None)
    try:
        url = await _lookup(db, sync, lookup_key(source, finding_id))
    except Exception as exc:  # the finding page never fails on a link
        logger.info("OpenCRQ finding link unreadable: %s", exc)
        url = None
    return _remember(finding_id, url)


async def _lookup(db: AsyncSession, sync: Any, key: str) -> str | None:
    from app.integrations.providers.opencrq._common import (_resolve_tenant,
                                                            _trpc)
    from app.services.inventory.opencrq_primary_assets import \
        _opencrq_connection

    connection = await _opencrq_connection(db, str(sync.owner_user_id))
    if isinstance(connection, str):
        return None
    base_url, headers = connection
    tenant, err = await _resolve_tenant(base_url, headers, str((sync.filters or {}).get("tenant_id") or ""))
    if err or not tenant:
        return None
    result, err = await _trpc(
        base_url,
        headers,
        LOOKUP_PROCEDURE,
        "lookup finding",
        input={"kind": "FINDING", "keys": [key]},
        tenant_id=str(tenant),
    )
    return None if err else first_url(result)
