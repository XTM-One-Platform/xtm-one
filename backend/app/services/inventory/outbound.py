# SPDX-License-Identifier: Apache-2.0

"""Outbound syncs of the organization profile: XTM One is the master (#1134 S3).

A sync has one direction and one master, never a free two-way merge:

- ``inbound`` (the default): the platform is the master; its rows are
  read-only in the profile (``organization_context_import``);
- ``outbound``: the XTM One list (typed, CSV, API or agent-maintained) is the
  master; the platform rows this sync CREATED follow it (created, updated,
  deleted to match). ``OrganizationContextSync.outbound_ids`` holds them,
  keyed on the XTM One row; a platform row the sync did not create is never
  touched.

:data:`DIRECTIONS` is the support matrix each source declares in the source catalog
(``InventorySource.pushes``); a pair without ``outbound`` names why. :func:`run_outbound` hands the sync to
the push of its section and platform, one module per platform: its plan is a pure rule, its run writes it
with the owner's token, like an inbound run.

An outbound sync's ``filters`` select the rows it pushes the way an import's select the rows it reads
(:func:`outbound_row_matches`): a row leaving the filter is deleted from the platform only when this sync
created it.
"""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.services.inventory.outbound_openaev import (
    run_findings as _run_openaev_findings,  # noqa: F401 - the findings push of the exposure layer reads it here
)
from app.services.inventory.outbound_plan import OutboundPlan, outbound_row_matches
from app.services.inventory.source_catalog import INVENTORY_SOURCES

#: The plan and the row filter are read from here by the pushes.
__all__ = ["OutboundPlan", "outbound_row_matches", "run_outbound"]

INBOUND = "inbound"
OUTBOUND = "outbound"
SYNC_DIRECTIONS: tuple[str, ...] = (INBOUND, OUTBOUND)
#: The findings push of a module (#5082): its own outbound sync, apart from the module's inventory (``assets``)
#: push. It sends the findings its filters keep and, for each, the one asset it sits on; it never reads or
#: writes the inventory sync's settings, and the inventory sync never carries a finding.
FINDINGS_SECTION = "findings"
#: The modules a findings push reaches.
FINDINGS_SOURCES: tuple[str, ...] = tuple(s.key for s in INVENTORY_SOURCES if FINDINGS_SECTION in s.pushes)


def _directions(section: str, refusal: str) -> tuple[tuple[str, ...], str]:
    if section == FINDINGS_SECTION:
        # #5082: the findings pushes, outbound only, one per module, apart from the inventory pushes.
        return (OUTBOUND,), ""
    return ((INBOUND,), refusal) if refusal else ((INBOUND, OUTBOUND), "")


#: (section, source) -> the directions supported, and why outbound is not (empty when it is).
DIRECTIONS: dict[tuple[str, str], tuple[tuple[str, ...], str]] = {
    (section, source.key): _directions(section, refusal)
    for source in INVENTORY_SOURCES
    for section, refusal in source.pushes.items()
}


def directions(section: str, source: str) -> tuple[tuple[str, ...], str]:
    """The directions *section* from *source* supports, and why outbound is not (empty when it is)."""
    return DIRECTIONS.get((section, source), ((INBOUND,), "This pairing reads only."))


def supports(section: str, source: str, direction: str) -> bool:
    return direction in directions(section, source)[0]


#: One push: ``(db, sync, ids, user_id=, apply=)`` -> the plan and the ids after the run.
Push = Callable[..., Awaitable[tuple[OutboundPlan, dict[str, str]]]]


def _pushes() -> dict[tuple[str, str], Push]:
    """The push of each section to each platform, one line per adapter."""
    from app.services.inventory import (
        outbound_openaev,
        outbound_opencrq,
        outbound_opencrq_primary_assets,
        outbound_opencti,
    )

    return {
        ("assets", outbound_openaev.OPENAEV): outbound_openaev.run_ai_targets,
        ("asset_groups", outbound_openaev.OPENAEV): outbound_openaev.run_asset_groups,
        ("assets", outbound_opencti.OPENCTI_SOURCE): outbound_opencti.run_opencti_outbound,
        ("assets", outbound_opencrq.OPENCRQ_SOURCE): outbound_opencrq.run_opencrq_assets_outbound,
        ("primary_assets", outbound_opencrq_primary_assets.OPENCRQ): (
            outbound_opencrq_primary_assets.run_primary_assets
        ),
    }


async def run_outbound(
    db: AsyncSession, sync: Any, *, user_id: uuid.UUID, apply: bool
) -> tuple[OutboundPlan, dict[str, str]]:
    """Plan and, with *apply*, write an outbound sync; ``(plan, outbound_ids after the run)``.

    Reads and writes with *user_id*'s token, through the push of the section and platform (:data:`DIRECTIONS`
    names the ones wired); a failed read writes nothing.
    """
    ids = dict(getattr(sync, "outbound_ids", None) or {})
    if not supports(sync.section, sync.source, OUTBOUND):
        return OutboundPlan(error=directions(sync.section, sync.source)[1] or "outbound is not supported"), ids
    if sync.section == FINDINGS_SECTION:
        from app.services import exposure_findings_push as findings_push

        return await findings_push.run_findings_outbound(db, sync, ids, user_id=user_id, apply=apply)
    return await _pushes()[sync.section, sync.source](db, sync, ids, user_id=user_id, apply=apply)
