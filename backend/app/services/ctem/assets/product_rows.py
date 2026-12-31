# SPDX-License-Identifier: Apache-2.0

"""The installed rows of an inventory that are another product than the one a CVE names (#7466).

The primary asset index reads names and versions alone, from a covering index (#6303). What a source says of a product
besides its name (its publisher, CPE and purl) is read here, by product, only for the products a version is about to be
compared on.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Iterable, Mapping

from sqlalchemy import any_, bindparam, or_, select
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.ctem.assets.product_identity import InstalledRow, Software, rows_of_other_products

logger = logging.getLogger(__name__)

#: The distinct (product, version, publisher, CPE, purl) one read answers at most.
MAX_ROWS = 20_000


async def identified_rows(
    db: AsyncSession, organization_id: uuid.UUID, keys: Iterable[str]
) -> tuple[InstalledRow, ...]:
    """The installed rows of the product *keys* a source identifies by more than their name, each once.

    By ``ix_organization_asset_software_org_product``. Past :data:`MAX_ROWS` the last version read is left out: the
    rows not read may agree with it.
    """
    from app.models.organization_asset import OrganizationAssetSoftware as Soft

    wanted = sorted(set(keys))
    if not wanted:
        return ()
    query = (
        select(Soft.product_key, Soft.version, Soft.vendor, Soft.cpe, Soft.purl)
        .where(
            Soft.organization_id == organization_id,
            Soft.product_key == any_(bindparam("identity_keys", wanted, type_=ARRAY(Soft.product_key.type))),
            or_(Soft.vendor != "", Soft.cpe != "", Soft.purl != ""),
        )
        .distinct()
        .order_by(Soft.product_key, Soft.version)
        .limit(MAX_ROWS + 1)
    )
    rows = [InstalledRow(*(str(value or "") for value in row)) for row in (await db.execute(query)).all()]
    if len(rows) > MAX_ROWS:
        logger.warning("CTEM: more than %d installed product identities, the rest unread", MAX_ROWS)
        last = rows[-1][:2]
        rows = [row for row in rows if row[:2] != last]
    return tuple(rows)


async def other_products(
    db: AsyncSession,
    organization_id: uuid.UUID,
    keys_of: Mapping[str, Iterable[str]],
    named: Mapping[str, tuple[Software, ...]],
) -> tuple[tuple[str, str, str], ...]:
    """:func:`rows_of_other_products` over the inventory; nothing is read when no reference is identified."""
    known = {ref: tuple(keys) for ref, keys in keys_of.items() if named.get(ref)}
    rows = await identified_rows(db, organization_id, (key for keys in known.values() for key in keys))
    return rows_of_other_products(rows, known, named)
