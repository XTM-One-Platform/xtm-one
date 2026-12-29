# SPDX-License-Identifier: Apache-2.0

"""OpenAEV as an inventory source: its assets, AI targets, asset groups and security platforms (#11780, #6761).

Read with the administrator's own token. An asset keeps its own category, subcategory and criticality
(#11781); a platform an import cannot read says why, never a guess.
"""

from __future__ import annotations

import logging
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import release_db_connection_before_loop
from app.core.failures import FailureKind, failure
from app.integrations.providers.openaev import inventory_reads, paths
from app.services.inventory.connectors.reading import (
    FilterOptions,
    ReadResult,
    SourceReader,
    SourceStatus,
    batch_taxonomy,
    chosen,
    option,
    source_filters,
    taxonomy_options,
    token_status,
)
from app.services.organization.profile import (
    ASSET_TAXONOMY,
    SoftwareEntry,
)

logger = logging.getLogger(__name__)


def _reads_ai_targets(filters: dict[str, Any], batch_type: str) -> bool:
    """Whether an OpenAEV assets read includes the AI targets: no endpoint-only filter, no other batch type."""
    picked = batch_taxonomy(batch_type) if batch_type else None
    if picked and picked[0] != "ai_target":
        return False
    if chosen(filters, "platform"):
        return False
    categories = [c.lower() for c in chosen(filters, "category")]
    return not categories or "ai_target" in categories


async def _read_openaev(
    db: AsyncSession, user_id: str, section: str, filters: dict[str, Any], batch_type: str
) -> ReadResult:
    from app.services.ctem.core.product_credentials import user_creds

    creds = await user_creds(db, user_id, "openaev")
    if creds is None:
        return ReadResult(
            error=failure("OpenAEV: not connected, or no token for this administrator", FailureKind.NO_CREDENTIAL)
        )
    base_url, headers = creds
    await release_db_connection_before_loop(db)  # never kept across the source's calls (#7308)
    text = str(filters.get("search") or "").strip()
    if section == "assets":
        asset_ids = None
        groups = chosen(filters, "asset_groups")
        if groups:
            asset_ids, err = await inventory_reads._openaev_group_members(base_url, headers, groups)
            if err:
                return ReadResult(error=err)
            if not asset_ids:
                return ReadResult(total=0)
        read = await inventory_reads._openaev_inventory(
            base_url,
            headers,
            inventory_reads.openaev_filter_group(filters, asset_ids=asset_ids),
            endpoints_only=bool(chosen(filters, "platform")),
        )
        read.rows = [r for r in (inventory_reads.openaev_asset(a, batch_type) for a in read.rows) if r]
        if read.error:
            return read
        await inventory_reads._openaev_group_memberships(base_url, headers, read)
        if not _reads_ai_targets(filters, batch_type):
            return read
        # #1501: OpenAEV's AI targets are assets too; an assets sync keeps them (and never drops them as gone).
        targets = await inventory_reads._openaev_search(
            base_url,
            headers,
            paths.AI_TARGETS_SEARCH,
            inventory_reads.openaev_filter_group(filters, asset_ids=asset_ids),
        )
        if targets.error:
            return ReadResult(error=targets.error)
        read.rows += [r for r in (inventory_reads.openaev_ai_target(a) for a in targets.rows) if r]
        read.truncated = read.truncated or targets.truncated
        if read.total is not None and targets.total is not None:
            read.total += targets.total
        return read
    if section == "asset_groups":
        tags = chosen(filters, "tags")
        group = (
            {
                "mode": "and",
                "filters": [{"key": "asset_group_tags", "mode": "or", "operator": "contains", "values": tags}],
            }
            if tags
            else None
        )
        read = await inventory_reads._openaev_search(base_url, headers, paths.ASSET_GROUPS_SEARCH, group, text)
        read.rows = [r for r in (inventory_reads.openaev_asset_group(g) for g in read.rows) if r]
        if read.error or not read.rows:
            return read
        # #1556: each group's members, kept in sync as memberships of the OpenAEV asset records.
        members, err = await inventory_reads._openaev_members_by_group(
            base_url, headers, [r.external_id for r in read.rows]
        )
        if err:
            read.error = err
            return read
        read.members, read.members_source = members, "openaev"
        return read
    if section == "software":
        read = await inventory_reads._openaev_search(
            base_url, headers, paths.SECURITY_PLATFORMS_SEARCH, inventory_reads.openaev_filter_group(filters)
        )
        seen: set[str] = set()
        rows: list[SoftwareEntry] = []
        for item in read.rows:
            product = str(item.get("asset_name") or item.get("security_platform_name") or "").strip()
            if product and product.casefold() not in seen:
                seen.add(product.casefold())
                # A product is keyed on its name: several security platforms may run one product.
                rows.append(
                    SoftwareEntry(product=product[:200], source="openaev", external_id=product.casefold()[:200])
                )
        read.rows = rows
        return read
    return ReadResult(error=f"OpenAEV cannot feed {section}")


async def _openaev_options(db: AsyncSession, user_id: str, section: str) -> FilterOptions:
    from app.services.ctem.core.product_credentials import user_creds

    result = FilterOptions()
    if section == "assets":
        result.options.update(taxonomy_options(upper=True))
        result.options["platform"] = [option(p) for p in inventory_reads.OPENAEV_PLATFORMS]
    if section == "software":
        # OpenAEV's security platform types are the subcategories of its security_platform category.
        result.options["type"] = [option(s.upper()) for s in ASSET_TAXONOMY["security_platform"]]
    wanted = set(source_filters(section, "openaev")) & {"tags", "asset_groups"}
    if not wanted:
        return result
    creds = await user_creds(db, user_id, "openaev")
    if creds is None:
        result.unavailable = {k: "not_connected" for k in wanted}
        return result
    base_url, headers = creds
    for key in inventory_reads.FILTER_LISTS:
        if key not in wanted:
            continue
        values, err = await inventory_reads.read_filter_values(base_url, headers, key)
        if err:
            logger.warning("Organization import: OpenAEV %s unreadable: %s", key, err)
            result.unavailable[key] = "unreadable"
            continue
        result.options[key] = values
    return result


class _OpenAEVReader(SourceReader):
    async def status(self, db: AsyncSession, user_id: str, source: str) -> SourceStatus:
        return await token_status(db, user_id, source)

    async def read(
        self, db: AsyncSession, user_id: str, source: str, section: str, filters: dict[str, Any], batch_type: str
    ) -> ReadResult:
        return await _read_openaev(db, user_id, section, filters, batch_type)

    async def options(self, db: AsyncSession, user_id: str, source: str, section: str) -> FilterOptions:
        return await _openaev_options(db, user_id, section)


READER = _OpenAEVReader()
