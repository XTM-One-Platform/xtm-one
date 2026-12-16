# SPDX-License-Identifier: Apache-2.0

"""The people an asset names, linked to the inventory identities they match (#5583).

An asset carries two people fields, both informational, neither one ever read to
route a case (the CTEM owner, ``asset_owners``, is the only routing owner):

- ``asset_owner``: the person or group accountable for the asset (a CMDB's
  owner, OpenCRQ's or OpenAEV's owner, a person's edit);
- ``device_user``: the person using the device, as an endpoint manager or an
  EDR reports it (Intune's primary user, the account Defender saw logged on).

Each is kept as the text its source sent. At read time the text is linked to
the inventory identity of the same name (an Entra or Okta user or group, an
asset of category ``identity``) when one exists, so the page opens the person
and the agents read whether the account is still active; otherwise the free
text stands alone. The same lookup answers the ticket rule's "is the person's
account still active" (``ctem_case_versions``).
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable, Mapping
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

#: The asset fields that name a person, in the order they are shown.
PEOPLE_FIELDS: tuple[str, ...] = ("asset_owner", "device_user")
#: The category of an inventory identity (a user or a group of a directory).
IDENTITY_CATEGORY = "identity"


def name_key(value: object) -> str:
    """A person's text as the inventory keys a name: spaces and case folded."""
    return " ".join(str(value or "").split()).casefold()


def _field(fields: Mapping[str, Any] | None, name: str) -> Any:
    entry = (fields or {}).get(name)
    return entry.get("value") if isinstance(entry, Mapping) else entry


def people_of(fields: Mapping[str, Any] | None) -> dict[str, str]:
    """The person texts an asset's merged ``fields`` hold, by field (empty ones left out)."""
    out: dict[str, str] = {}
    for name in PEOPLE_FIELDS:
        text = str(_field(fields, name) or "").strip()
        if text:
            out[name] = text[:200]
    return out


def link(text: str, identities: Mapping[str, dict[str, Any]]) -> dict[str, Any]:
    """*text* as shown: ``{name, identity}``, ``identity`` the matching inventory identity or ``None`` (free text)."""
    return {"name": text, "identity": identities.get(name_key(text))}


async def identities_by_name(
    db: AsyncSession, organization_id: uuid.UUID, names: Iterable[str]
) -> dict[str, dict[str, Any]]:
    """The inventory identities whose name matches one of *names*: ``{name_key: {id, name, status, subcategory}}``.

    One query on the indexed ``name_key``; an asset of another category with the same name is no identity.
    """
    from app.models.organization_asset import OrganizationAsset

    keys = sorted({k for k in (name_key(n) for n in names) if k})
    if not keys:
        return {}
    out: dict[str, dict[str, Any]] = {}
    for asset_id, name, key, fields in (
        await db.execute(
            select(OrganizationAsset.id, OrganizationAsset.name, OrganizationAsset.name_key, OrganizationAsset.fields)
            .where(OrganizationAsset.organization_id == organization_id, OrganizationAsset.name_key.in_(keys))
            .order_by(OrganizationAsset.name)
        )
    ).all():
        if str(_field(fields, "category") or "") != IDENTITY_CATEGORY:
            continue
        out.setdefault(
            name_key(key),
            {
                "id": str(asset_id),
                "name": str(name or ""),
                "status": str(_field(fields, "status") or "").casefold() or None,
                "subcategory": str(_field(fields, "subcategory") or "") or None,
            },
        )
    return out


def account_active(identity: Mapping[str, Any] | None) -> bool | None:
    """Whether an identity's account is active: ``None`` when no identity matched or its status is unknown."""
    if not identity:
        return None
    status = str(identity.get("status") or "")
    if not status:
        return None
    return status not in {"inactive", "disabled"}


async def linked_people(
    db: AsyncSession, organization_id: uuid.UUID, fields_by_asset: Mapping[str, Mapping[str, Any] | None]
) -> dict[str, dict[str, dict[str, Any]]]:
    """Per asset id, its people fields linked: ``{asset_id: {"asset_owner": {name, identity}, ...}}``."""
    texts = {asset_id: people_of(fields) for asset_id, fields in fields_by_asset.items()}
    identities = await identities_by_name(db, organization_id, (t for p in texts.values() for t in p.values()))
    return {asset_id: {f: link(t, identities) for f, t in people.items()} for asset_id, people in texts.items()}


__all__ = [
    "IDENTITY_CATEGORY",
    "PEOPLE_FIELDS",
    "account_active",
    "identities_by_name",
    "link",
    "linked_people",
    "name_key",
    "people_of",
]
