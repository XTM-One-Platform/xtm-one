# SPDX-License-Identifier: Apache-2.0

"""Repairing the asset aliases a case holds."""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.services.ctem.assets import asset_keys
from app.services.ctem.assets import case_assets as ctem_case_assets
from app.services.ctem.cases import view_generation


async def repair_case_asset_aliases(
    db: AsyncSession, organization_id: uuid.UUID, *, dry_run: bool = True
) -> dict[str, Any]:
    """The open cases that fold one inventory asset named twice at read, and their views refreshed (#4295, #4351).

    No case stores its assets: a case read builds them from its members (#2635), and since #4295
    folds them by inventory identity. Nothing here writes to the database (``stored_changes`` 0).
    The dry run counts the open cases whose signal members name an inventory asset under more than
    one name (``cases_folded_at_read``) and the duplicate names the read folds (``assets_merged``);
    those counts come from the stored signal names, so they are the same before and after an apply.
    The apply refreshes the cached views of their verticals (``view_cache_refreshed``: a generation
    bump, the next read of each viewer rebuilds folded, nothing removed) and answers ``post_check``:
    the listed cases read again through the same fold, ``cases_still_listing_duplicates`` 0 when the
    fold holds. Product members (OpenCTI, OpenAEV) are read with a viewer's own credentials and are
    not counted here; they fold the same way at the next view build.
    """
    names_by_case, verticals = await ctem_case_assets._signal_names_by_case(db, organization_id)
    resolved = await ctem_case_assets.inventory_names(
        db, organization_id, {n for names in names_by_case.values() for n in names}
    )
    folded_cases: list[str] = []
    merged = 0
    for case_id, names in names_by_case.items():
        folded, _aliases = ctem_case_assets.fold_names(names, resolved)
        distinct = len({asset_keys.asset_key(n) for n in names if asset_keys.asset_key(n)})
        if distinct > len(folded):
            folded_cases.append(case_id)
            merged += distinct - len(folded)
    answer: dict[str, Any] = {
        "dry_run": dry_run,
        "open_cases_read": len(names_by_case),
        "cases_folded_at_read": len(folded_cases),
        "assets_merged": merged,
        "case_ids": sorted(folded_cases)[: ctem_case_assets._REPAIR_IDS],
        "stored_changes": 0,
        "note": ctem_case_assets.REPAIR_ALIASES_NOTE,
        "members": "signal members only; product members fold at the next view build",
    }
    if not dry_run and folded_cases:
        refreshed = sorted({verticals[c] for c in folded_cases})
        for vertical in refreshed:
            await view_generation.forget_all_views(vertical)
        answer["view_cache_refreshed"] = refreshed
        answer["view_cache_note"] = ctem_case_assets.VIEW_REFRESH_NOTE
    if not dry_run:
        answer["post_check"] = await ctem_case_assets._post_check(db, organization_id, folded_cases)
    return answer
