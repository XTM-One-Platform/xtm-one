# SPDX-License-Identifier: Apache-2.0

"""The primary assets and shipped products of the inventory, in their own table (#5251 S4b).

The software is no entry since #5261: the Software entities (``software_store``) are its one
store, and ``s5261soft01`` moved the rows of kind ``software`` there.

The organization profile (``services/organization/profile.py``) held these three
lists in its JSON. They belong to the inventory: ``models/inventory_entries.py``
stores one row per entry. The profile model keeps the three fields, so every
reader of ``profile.primary_assets``, ``profile.software`` and
``profile.shipped_products`` is unchanged: the table's rows are laid over the
profile when it is read (:func:`stored_lists`, joined to the settings fields by
``services/domain_settings.attach``) and a profile save writes them back
(:func:`write_from_profile`); the profile JSON no longer stores them.

Since #5263 S2 the primary assets are inventory entities with one record per source
(``services/inventory/primary_asset_store.py``): this module routes the ``primary_assets``
field there and no longer reads or writes ``inventory_entries`` rows of kind ``primary_asset``.
``ENTRY_KINDS`` keeps the kind: it is the contract of the #5251 migration.
"""

import logging
import uuid
from collections.abc import Mapping
from typing import Any

from pydantic import BaseModel
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.inventory_entries import InventoryEntry

logger = logging.getLogger(__name__)

#: The profile list of each entry kind, and the key its name is read from.
#: ``alembic/versions/s5251domset01_*`` moved the same, and ``software`` (gone since #5261).
ENTRY_KINDS: dict[str, tuple[str, str]] = {
    "primary_assets": ("primary_asset", "name"),
    "shipped_products": ("shipped_product", "product"),
}

#: The profile fields a stored profile JSON never carries: the inventory table's, and ``software``,
#: read from the Software entities (``organization.profile.software_profile``) and never saved (#5261).
ENTRY_FIELDS: frozenset[str] = frozenset({*ENTRY_KINDS, "software"})

#: The profile field whose rows the entity store holds (#5263 S2), never this table.
STORE_FIELD = "primary_assets"

_FIELD_OF_KIND: dict[str, str] = {kind: field for field, (kind, _name) in ENTRY_KINDS.items() if field != STORE_FIELD}


async def stored_lists(db: Any, organization_id: object) -> dict[str, list[dict[str, Any]]]:
    """The lists the inventory table holds for *organization_id*, by profile field, in their order.

    A list with no row is left out (the caller keeps the profile's value). Never raises: a
    session that cannot answer (a test double, a read refused) answers ``{}``; the read runs in
    its own savepoint so a refused read never aborts the caller's transaction.
    """
    if not isinstance(organization_id, uuid.UUID) or not isinstance(db, AsyncSession):
        return {}
    try:
        async with db.begin_nested():
            rows = (
                await db.execute(
                    select(InventoryEntry.kind, InventoryEntry.data)
                    .where(InventoryEntry.organization_id == organization_id)
                    .order_by(InventoryEntry.kind, InventoryEntry.position)
                )
            ).all()
    except Exception:  # never a reason to fail a read: the profile's values stand
        logger.debug("inventory entries unreadable for %s", organization_id, exc_info=True)
        return {}
    held: dict[str, list[dict[str, Any]]] = {}
    for kind, data in rows:
        field = _FIELD_OF_KIND.get(str(kind))
        if field is not None and isinstance(data, Mapping):
            held.setdefault(field, []).append(dict(data))
    from app.services.inventory.primary_asset_store import stored_rows

    primary_assets = await stored_rows(db, organization_id)
    if primary_assets is not None:
        held[STORE_FIELD] = primary_assets
    return held


def entry_name(field: str, row: Mapping[str, Any]) -> str:
    """The name an entry of *field* is looked up by (the primary asset's name, else the product)."""
    return str(row.get(ENTRY_KINDS[field][1]) or "").strip()[:200]


async def write_from_profile(
    db: AsyncSession,
    organization_id: uuid.UUID,
    profile: BaseModel,
    *,
    renamed_primary_assets: Mapping[str, str] | None = None,
    actor: str = "",
) -> list[str]:
    """Write the inventory lists a saved profile carries to the table; the fields whose rows changed.

    A list whose stored rows are the same is left as it is. A changed list replaces its rows
    whole (the order is the list's). A profile model without these fields (a tracked
    organization's) writes nothing. *renamed_primary_assets* (new name -> previous name) and *actor*
    go to ``primary_asset_store.write_rows`` (#6629).
    """
    dumped = profile.model_dump(mode="json")
    present = [field for field in ENTRY_KINDS if field in dumped]
    if not present:
        return []
    stored = await stored_lists(db, organization_id)
    changed: list[str] = []
    for field in present:
        rows = [dict(row) for row in dumped.get(field) or [] if isinstance(row, Mapping)]
        if stored.get(field, []) == rows:
            continue
        if field == STORE_FIELD:
            from app.services.inventory.primary_asset_store import write_rows

            if await write_rows(db, organization_id, rows, renamed=renamed_primary_assets, actor=actor):
                changed.append(field)
            continue
        kind = ENTRY_KINDS[field][0]
        await db.execute(
            delete(InventoryEntry).where(InventoryEntry.organization_id == organization_id, InventoryEntry.kind == kind)
        )
        for position, row in enumerate(rows, start=1):
            db.add(
                InventoryEntry(
                    organization_id=organization_id,
                    kind=kind,
                    position=position,
                    name=entry_name(field, row),
                    data=row,
                )
            )
        changed.append(field)
    if changed:
        await db.flush()
    return changed
