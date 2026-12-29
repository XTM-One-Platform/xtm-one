# SPDX-License-Identifier: Apache-2.0

"""Setting apart the members a fix does not cover."""

from __future__ import annotations

import uuid
from typing import TYPE_CHECKING, Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.ctem.risks import close_reasons

if TYPE_CHECKING:
    from app.services.ctem.assets.case_signal_devices import SignalNames


async def read_members(db: AsyncSession, case: Any, named: SignalNames) -> dict[str, Any]:
    """The inventory's answer on the members of a patch case, ready for ``ctem_case_versions.set_apart_unaffected``."""
    from app.services.ctem.assets import case_assets
    from app.services.ctem.assets import case_versions as versions

    answer = await versions.assets_for_case(db, case, named.issues())
    rows = answer.get("assets") or []
    await case_assets.resolve_named_rows(
        db,
        getattr(case, "organization_id", None),
        rows,
        # #6688: resolved as the case page resolves them (#5987), so both judge the same device.
        device_ids=await case_assets.case_device_ids(db, getattr(case, "id", None)),
    )
    case_assets.mark_inventory_rows(rows)
    # #6772: nor is one the inventory lists no software on.
    await versions.mark_software_known(db, case, answer)
    return answer


async def set_apart_members(db: AsyncSession, case: Any, signals: list[Any]) -> list[str] | None:
    """The inventory names of the members the table of a patch case sets apart (#7056), the "set apart" note's list.

    One rule for the table and the note: ``ctem_case_versions.set_apart_unaffected`` with the versions *signals* report,
    then the case's table, where a finding still open keeps its device affected. ``None`` when the case names no asset
    or when a read is not whole: the note then says nothing, never a device the next read takes back. Raises when the
    devices of the signals cannot be told.
    """
    from app.models.organization_asset import OrganizationAsset
    from app.services.ctem.assets import case_versions as versions
    from app.services.ctem.cases import case_asset_table as asset_table

    named = await close_reasons.names_of(db, case, signals)
    if not named.issues():
        return None
    answer = await read_members(db, case, named)
    if not versions.set_apart_is_whole(answer):
        return None
    versions.set_apart_unaffected(answer, versions.signal_versions_of(signals, named))
    apart = {
        str(row["asset_id"]): str(row["name"])
        for row in answer.get("assets") or ()
        if row.get("apart_reason") == versions.APART_PRODUCT_NOT_SEEN
    }
    if not apart:
        return []
    table = (await asset_table.read(db, case, answer))["asset_table"]
    if table["findings_unread"]:
        return None
    for row in table["rows"]:
        if row["apart_reason"] != versions.APART_PRODUCT_NOT_SEEN:
            apart.pop(str(row["asset_id"]), None)
    asset = OrganizationAsset
    shown = await db.execute(select(asset.id, asset.name).where(asset.id.in_([uuid.UUID(a) for a in apart])))
    apart |= {str(asset_id): str(name) for asset_id, name in shown.all() if name}
    return sorted(apart.values())
