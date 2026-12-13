# SPDX-License-Identifier: Apache-2.0
"""The validation scopes a case offers, read without opening a gate (#3052, ``dev-docs/ctem-cases.md``).

The validation gate of #3030 offers a bounded case (at most 50 assets) its own
assets with no scope decision, and a broad case three scopes, default first: the
scenario's own targets (the whole asset group(s), counted from OpenAEV when the
gate is filed), the organization's validation sample group of each platform
(``validation_sample_groups``, counted from the inventory) and a custom set the
person names. One is recommended (#5355): the sample when a configured sample
group is held by the inventory, else the default. ``get_ctem_case`` and the case
API answer the same list as ``validation_scopes`` so it can be checked read-only.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Iterable, Mapping
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

#: The most assets a case is validated on with no scope decision (the gate's bounded case).
BOUNDED_MAX = 50
#: How many assets the agent samples on a platform without a sample group.
AGENT_SAMPLE = 3
#: Why the default scope carries no count before the gate.
DEFAULT_COUNT_REASON = "counted from the scenario's target groups in OpenAEV when the gate is filed"


def candidate_scopes(
    case_assets: Iterable[Any] | None,
    samples: Iterable[Mapping[str, Any]] | None,
    group_counts: Mapping[str, Mapping[str, Any]] | None,
) -> dict[str, Any]:
    """The scopes a validation of the case offers, with their asset counts (pure).

    *case_assets* are the case's assets (``get_ctem_case`` ``assets``); *samples*
    the profile's ``validation_sample_groups``; *group_counts* the inventory's
    OpenAEV groups by OpenAEV id, ``{name, asset_count}``. A sample group the
    inventory does not hold has ``asset_count`` ``None`` and ``in_inventory`` false.
    """
    assets = [a for a in case_assets or [] if a]
    count = len(assets)
    if 0 < count <= BOUNDED_MAX:
        return {
            "bounded": True,
            "case_asset_count": count,
            "scopes": [{"kind": "case_assets", "asset_count": count, "recommended": True}],
        }
    counts = group_counts or {}
    groups: list[dict[str, Any]] = []
    for sample in samples or []:
        group_id = str(sample.get("asset_group_id") or "").strip()
        if not group_id:
            continue
        held = counts.get(group_id)
        groups.append(
            {
                "platform": sample.get("platform"),
                "asset_group_id": group_id,
                "name": (held or {}).get("name") or sample.get("name") or group_id,
                "asset_count": int(held["asset_count"]) if held is not None else None,
                "in_inventory": held is not None,
            }
        )
    known = [g["asset_count"] for g in groups if g["asset_count"] is not None]
    # One recommendation (#5355): a configured sample group the inventory holds is the scope the
    # validation card and the agent recommend for a broad case, so the list says the same; the
    # default (every target, not counted before the gate) stays recommended only without one.
    sample_first = any(g["in_inventory"] for g in groups)
    sample_scope: dict[str, Any] = {
        "kind": "sample",
        "recommended": sample_first,
        "groups": groups,
        "asset_count": sum(known) if groups and len(known) == len(groups) else None,
    }
    if not groups:
        # No sample group set: the agent picks a few assets of each platform present.
        sample_scope["agent_pick"] = AGENT_SAMPLE
    return {
        "bounded": False,
        "case_asset_count": count,
        "scopes": [
            {
                "kind": "default",
                "recommended": not sample_first,
                "asset_count": None,
                "count_note": DEFAULT_COUNT_REASON,
            },
            sample_scope,
            {"kind": "custom", "recommended": False, "asset_count": None},
        ],
    }


async def sample_group_counts(
    db: AsyncSession, organization_id: uuid.UUID, group_ids: Iterable[str]
) -> dict[str, dict[str, Any]]:
    """The inventory's OpenAEV groups among *group_ids*: ``{OpenAEV id: {name, asset_count}}``."""
    from sqlalchemy import select

    from app.models.organization_asset_record import OrganizationAssetGroup
    from app.services.inventory import asset_records as records

    wanted = sorted({str(g) for g in group_ids if g})
    if not wanted:
        return {}
    rows = (
        await db.execute(
            select(OrganizationAssetGroup.id, OrganizationAssetGroup.external_id, OrganizationAssetGroup.name).where(
                OrganizationAssetGroup.organization_id == organization_id,
                OrganizationAssetGroup.source == "openaev",
                OrganizationAssetGroup.external_id.in_(wanted),
            )
        )
    ).all()
    if not rows:
        return {}
    members = await records.group_member_counts(db, organization_id)
    return {
        str(external_id): {"name": str(name), "asset_count": int(members.get(row_id, 0))}
        for row_id, external_id, name in rows
    }


async def for_case(db: AsyncSession, case: Any, rendered: Mapping[str, Any]) -> dict[str, Any] | None:
    """``validation_scopes`` of one case read (read-only), or ``None`` when it cannot be computed now.

    Never fails the case read: a profile or inventory read that fails answers ``None``. The reads run in a
    savepoint, so a database error rolls back to it and leaves the request's transaction usable.
    """
    from app.services.organization import profile as org_context

    organization_id = getattr(case, "organization_id", None)
    if not isinstance(organization_id, uuid.UUID):
        return None
    try:
        async with db.begin_nested():
            row = await org_context.current_version(db, organization_id)
            # Parsed once per saved version on this worker (#3164), not on every case read.
            profile = await org_context.settings_profile(db, row)
            samples = [g.model_dump() for g in profile.validation_sample_groups]
            counts = await sample_group_counts(db, organization_id, (s["asset_group_id"] for s in samples))
    except Exception:
        logger.info("CTEM validation scopes unreadable for case %s", getattr(case, "id", None), exc_info=True)
        return None
    return candidate_scopes(rendered.get("assets"), samples, counts)
