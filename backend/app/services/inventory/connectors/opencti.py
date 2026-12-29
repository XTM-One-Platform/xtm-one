# SPDX-License-Identifier: Apache-2.0

"""OpenCTI as an inventory source: its Systems as assets, its PIRs (#11780, #6761).

Read with the administrator's own token. A System that names no category takes the one picked for the batch
(:func:`~app.services.inventory.connectors.reading.batch_taxonomy`).
"""

from __future__ import annotations

import logging
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import release_db_connection_before_loop
from app.core.failures import FailureKind, failure
from app.integrations.providers.opencti import systems
from app.services.inventory.connectors.reading import (
    READ_ALL,
    FilterOptions,
    ReadResult,
    SourceReader,
    SourceStatus,
    chosen,
    source_filters,
    token_status,
)

logger = logging.getLogger(__name__)


async def _read_opencti(
    db: AsyncSession, user_id: str, section: str, filters: dict[str, Any], batch_type: str
) -> ReadResult:
    from app.integrations.providers.opencti._common import _client
    from app.services.ctem.core.product_credentials import user_creds
    from app.services.organization.opencti_pirs import opencti_pirs, read_all_pirs

    creds = await user_creds(db, user_id, "opencti")
    if creds is None:
        return ReadResult(
            error=failure("OpenCTI: not connected, or no token for this administrator", FailureKind.NO_CREDENTIAL)
        )
    base_url, headers = creds
    await release_db_connection_before_loop(db)  # never kept across the source's calls (#7308)
    result = ReadResult()
    async with _client(headers, timeout=30) as client:
        if section == "pirs":
            data, err = await read_all_pirs(client, base_url, headers)
            if err:
                return ReadResult(error=failure(f"OpenCTI PIRs: {err}", err))
            picked = set(chosen(filters, "pir_ids"))
            rows = [row for row in opencti_pirs(data) if not picked or row["id"] in picked]
            return ReadResult(rows=rows, total=len(rows))
        if section != "assets":
            return ReadResult(error=f"OpenCTI cannot feed {section}")
        taxonomy, err = await systems.opencti_has_system_taxonomy(client, base_url, headers)
        if err:
            return ReadResult(error=failure(f"OpenCTI: {err}", err))
        if not taxonomy:
            # An OpenCTI before #19943 rejects a filter on attributes it does not have.
            filters = {k: v for k, v in filters.items() if k not in systems.OPENCTI_SYSTEM_ATTRIBUTES}
        nodes, result.total, err = await systems.read_systems(
            client, base_url, headers, filters, taxonomy=taxonomy, cap=READ_ALL
        )
        if err:
            return ReadResult(error=failure(f"OpenCTI: {err}", err))
    result.truncated = result.total is not None and result.total > READ_ALL
    result.rows = [r for r in (systems.opencti_system(n, batch_type) for n in nodes[:READ_ALL]) if r]
    result.batch_typed = sum(1 for n in nodes[:READ_ALL] if not systems.opencti_system_has_type(n))
    return result


async def _opencti_options(db: AsyncSession, user_id: str) -> FilterOptions:
    from app.integrations.providers.opencti._common import _client
    from app.services.ctem.core.product_credentials import user_creds

    result = FilterOptions()
    creds = await user_creds(db, user_id, "opencti")
    if creds is None:
        result.unavailable = {k: "not_connected" for k in source_filters("assets", "opencti")}
        return result
    base_url, headers = creds
    async with _client(headers, timeout=30) as client:
        values, err = await systems.read_filter_values(client, base_url, headers)
        if err:
            logger.warning("Organization import: OpenCTI filter values unreadable: %s", err)
            for key in ("labels", "markings", "created_by", "creator"):
                result.unavailable[key] = "unreadable"
        else:
            result.options.update(values)
        taxonomy, err = await systems.opencti_has_system_taxonomy(client, base_url, headers)
        if not taxonomy:
            for key in systems.OPENCTI_SYSTEM_ATTRIBUTES:
                result.unavailable[key] = "unreadable" if err else "no_system_taxonomy"
            return result
        for key, category in systems.OPENCTI_SYSTEM_VOCABULARIES.items():
            values_of_key, err = await systems.read_vocabulary(client, base_url, headers, key)
            if err:
                logger.warning("Organization import: OpenCTI vocabulary %s unreadable: %s", category, err)
                result.unavailable[key] = "unreadable"
                continue
            result.options[key] = values_of_key
    return result


class _OpenCTIReader(SourceReader):
    async def status(self, db: AsyncSession, user_id: str, source: str) -> SourceStatus:
        return await token_status(db, user_id, source)

    async def read(
        self, db: AsyncSession, user_id: str, source: str, section: str, filters: dict[str, Any], batch_type: str
    ) -> ReadResult:
        return await _read_opencti(db, user_id, section, filters, batch_type)

    async def options(self, db: AsyncSession, user_id: str, source: str, section: str) -> FilterOptions:
        return await _opencti_options(db, user_id) if section == "assets" else FilterOptions()


READER = _OpenCTIReader()
