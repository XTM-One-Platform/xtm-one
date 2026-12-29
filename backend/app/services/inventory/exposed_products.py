# SPDX-License-Identifier: Apache-2.0

"""Which products of the organization's stack are installed on an asset an attacker can reach (#2877, #7309).

The Exposed layer of the CTEM funnel asks it of the whole inventory. Joining every installation to its asset's
``fields`` fetched and unpacked that JSON record once per installation, and decoded each copy on the event loop: on a
large estate the statement ran into its timeout and the posture build waited for it. Here:

- the assets proven unreachable are read first, one row per asset, from the few fields the rule reads;
- each product is then one index probe (``ix_organization_asset_software_org_product``) that stops at its first
  installation on another asset;
- only a product whose first installation names another vendor than the stack's is read whole.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Iterable, Mapping, Sequence
from typing import Any

from sqlalchemy import ColumnElement, String, cast, column, func, literal, select, true
from sqlalchemy.dialects.postgresql import ARRAY, JSONB, UUID
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.organization_asset import OrganizationAsset, OrganizationAssetSoftware
from app.services.asset_reachability import REACHABILITY_FIELDS, UNREACHABLE, asset_reachability
from app.services.inventory.software_store import _key, display_name


def proven_unreachable(name: str, fields: Mapping[str, Any] | None, groups: Iterable[Any]) -> bool:
    """Whether the canonical asset *name* with its *fields* (``{field: {value: ...}}``) is proven unreachable (#2877)."""
    flat: dict[str, Any] = {
        key: (value.get("value") if isinstance(value, dict) else value) for key, value in (fields or {}).items()
    }
    flat["name"] = name
    return asset_reachability(flat, groups)[0] == UNREACHABLE


async def unreachable_asset_ids(db: AsyncSession, organization_id: uuid.UUID, groups: list[Any]) -> list[uuid.UUID]:
    """The assets of *organization_id* proven unreachable, from one unpacking of each asset's record.

    Only an asset that says it is not internet facing can be (rule 4 of :mod:`app.services.asset_reachability`), so
    the others are never sent.
    """
    asset = OrganizationAsset
    record = (
        func.jsonb_to_record(asset.fields)
        .table_valued(*(column(name, JSONB) for name in REACHABILITY_FIELDS))
        .render_derived(name="reach_fields", with_types=True)
    )
    facing = record.c.internet_facing
    said = func.coalesce(facing["value"].astext, facing.op("#>>")(cast(literal([]), ARRAY(String))))
    result = await db.execute(
        select(asset.id, asset.name, *(record.c[name] for name in REACHABILITY_FIELDS))
        .select_from(asset)
        .join(record, true())
        .where(asset.organization_id == organization_id, func.lower(func.btrim(said)) == "no")
    )
    rows: Sequence[Any] = result.all()
    return [
        asset_id
        for asset_id, name, *values in rows
        if proven_unreachable(name or "", dict(zip(REACHABILITY_FIELDS, values, strict=True)), groups)
    ]


def product_keys_of(labels: Iterable[str]) -> dict[str, set[str]]:
    """Stored product key -> the folded labels an installation of that product may be named (pure).

    A label is :func:`~app.services.inventory.software_store.display_name`: the product, or the vendor then the
    product. So the product of a label is the label itself or its last words.
    """
    out: dict[str, set[str]] = {}
    for label in labels:
        words = _key(label).split(" ")
        for start in range(len(words)):
            out.setdefault(" ".join(words[start:]), set()).add(label.strip().lower())
    out.pop("", None)
    return out


async def exposed_labels(
    db: AsyncSession, organization_id: uuid.UUID, labels: Iterable[str], groups: list[Any]
) -> list[str]:
    """The *labels* installed on at least one asset not proven unreachable, sorted."""
    by_label = {label.strip().lower(): label for label in labels if label.strip()}
    keys = await asyncio.to_thread(product_keys_of, list(by_label.values()))
    if not keys:
        return []
    inst = OrganizationAssetSoftware
    where: list[ColumnElement[bool]] = [inst.organization_id == organization_id]
    unreachable = await unreachable_asset_ids(db, organization_id, groups)
    if unreachable:
        dropped = func.unnest(cast(unreachable, ARRAY(UUID(as_uuid=True)))).column_valued("dropped")
        where.append(inst.asset_id.not_in(select(dropped)))

    def named(vendor: str | None, product: str | None) -> str:
        return display_name(vendor or "", product or "").lower()

    wanted = func.unnest(cast(sorted(keys), ARRAY(String))).table_valued("key").render_derived(name="wanted")
    # Ordered as the index is, so a product is one descent of it whatever its number of installations.
    first = (
        select(inst.vendor, inst.product)
        .where(*where, inst.product_key == wanted.c.key)
        .order_by(inst.version)
        .limit(1)
        .lateral("first_installation")
    )
    probes = await db.execute(
        select(wanted.c.key, first.c.vendor, first.c.product).select_from(wanted.join(first, true()))
    )
    probed: Sequence[Any] = probes.all()
    found = {name for _key_, vendor, product in probed if (name := named(vendor, product)) in by_label}
    # A product several vendors ship: its first installation may be another vendor's than the label's.
    rest = sorted(key for key, _vendor, _product in probed if keys[key] - found)
    if rest:
        others = await db.execute(
            select(inst.vendor, inst.product)
            .where(*where, inst.product_key == func.any(cast(rest, ARRAY(String))))
            .distinct()
        )
        found.update(name for vendor, product in others.all() if (name := named(vendor, product)) in by_label)
    return sorted(by_label[name] for name in found)
