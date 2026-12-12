# SPDX-License-Identifier: Apache-2.0

"""The owner of an asset: an XTM One user or group, set or inherited (#5150, slice 1 of #5147).

An owner is a reference to a platform account or a platform group (a team),
never text (``models/organization_asset_owner.py``). The effective owner of an
asset comes, in order:

1. the owner set on the asset itself (an override);
2. else the owner of an asset group it belongs to, inherited: when several of
   its groups have an owner, the smallest group (fewest assets, then the name)
   wins and the owners of the others are contributors;
3. else the instance default case owner (``case_default_owner``, #4963);
4. else none.

Primary assets are business context and never give an owner. The device user an
endpoint source reports (Intune's primary user, the account Defender saw) is the
asset's ``device_user``, shown and never an owner.

A sync source only suggests an owner (:func:`suggest_owner`): applied when its
text names an active user (email) or a platform group (name), else kept as an
unresolved text for an administrator to map; never over an owner a person set.

:func:`pick_owner` and :func:`match_text` are pure (testable); the reads and
writes take an ``AsyncSession``.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.organization_asset_owner import OrganizationAssetOwner

#: Where an effective owner comes from.
FROM_ASSET = "asset"
FROM_GROUP = "asset_group"
FROM_DEFAULT = "default"
#: Who set an owner row.
BY_PERSON = "person"
BY_SUGGESTION = "suggestion"
#: Record sources whose ``owner`` is the device user (endpoint managers, EDRs): never an owner.
DEVICE_USER_SOURCES: frozenset[str] = frozenset({"intune", "tanium", "defender", "crowdstrike", "sentinelone"})
#: Record sources a person writes: their owner text is set from the inventory, never suggested.
HAND_SOURCES: frozenset[str] = frozenset({"manual", "csv", "api"})


def _key(value: object) -> str:
    return " ".join(str(value or "").split()).casefold()


@dataclass(frozen=True)
class OwnerRef:
    """A user or a group of the platform (one of the two ids is set)."""

    user_id: uuid.UUID | None = None
    group_id: uuid.UUID | None = None

    @property
    def kind(self) -> str:
        return "group" if self.group_id is not None else "user"

    def as_dict(self) -> dict[str, str]:
        ref = self.group_id if self.group_id is not None else self.user_id
        return {"kind": self.kind, "id": str(ref)}


@dataclass(frozen=True)
class GroupOwner:
    """An asset group an asset belongs to, its size and its owner (``None``: no owner)."""

    group_id: uuid.UUID
    name: str
    size: int
    owner: OwnerRef | None


@dataclass(frozen=True)
class EffectiveOwner:
    """The owner an asset resolves to, where it comes from, and the other group owners (contributors)."""

    owner: OwnerRef | None
    origin: str | None = None
    #: The asset group the owner is inherited from (``FROM_GROUP`` only).
    via_group: GroupOwner | None = None
    contributors: tuple[OwnerRef, ...] = field(default_factory=tuple)

    def as_dict(self) -> dict[str, Any]:
        return {
            "owner": self.owner.as_dict() if self.owner is not None else None,
            "origin": self.origin,
            "via_group": (
                {"id": str(self.via_group.group_id), "name": self.via_group.name} if self.via_group else None
            ),
            "contributors": [c.as_dict() for c in self.contributors],
        }


def pick_owner(asset_owner: OwnerRef | None, groups: Iterable[GroupOwner], default: OwnerRef | None) -> EffectiveOwner:
    """The effective owner (pure): the asset's own, else the smallest owned group's, else the default.

    Among the owned groups the smallest (fewest assets) wins, ties broken by the
    group name then id; the other groups' owners, once each and never the
    winner, are the contributors. An asset owner of its own keeps the group
    owners as contributors too.
    """
    owned = sorted(
        (g for g in groups if g.owner is not None),
        key=lambda g: (g.size, _key(g.name), str(g.group_id)),
    )
    if asset_owner is not None:
        return EffectiveOwner(asset_owner, FROM_ASSET, None, _contributors(owned, asset_owner))
    first_owner = owned[0].owner if owned else None
    if first_owner is not None:
        return EffectiveOwner(first_owner, FROM_GROUP, owned[0], _contributors(owned[1:], first_owner))
    if default is not None:
        return EffectiveOwner(default, FROM_DEFAULT)
    return EffectiveOwner(None)


def _contributors(groups: Sequence[GroupOwner], owner: OwnerRef) -> tuple[OwnerRef, ...]:
    out: list[OwnerRef] = []
    for g in groups:
        if g.owner is not None and g.owner != owner and g.owner not in out:
            out.append(g.owner)
    return tuple(out)


def match_text(
    text: object, users_by_email: Mapping[str, uuid.UUID], groups_by_name: Mapping[str, uuid.UUID]
) -> OwnerRef | None:
    """The user (by email, case-insensitive) or group (by name) an owner *text* names (pure); ``None``: neither."""
    email = str(text or "").strip().lower()
    if "@" in email and email in users_by_email:
        return OwnerRef(user_id=users_by_email[email])
    group = groups_by_name.get(_key(text))
    return OwnerRef(group_id=group) if group is not None else None


async def lookup(db: AsyncSession, texts: Iterable[str]) -> tuple[dict[str, uuid.UUID], dict[str, uuid.UUID]]:
    """Active users by lower-cased email and platform groups by lower-cased name, for the *texts* given."""
    from app.models.group import Group
    from app.models.user import User

    wanted = {str(t).strip() for t in texts if str(t or "").strip()}
    if not wanted:
        return {}, {}
    emails = sorted({t.lower() for t in wanted if "@" in t})
    names = sorted({_key(t) for t in wanted})
    users: dict[str, uuid.UUID] = {}
    if emails:
        rows = await db.execute(
            select(User.id, func.lower(User.email)).where(func.lower(User.email).in_(emails), User.is_active.is_(True))
        )
        users = {str(email): user_id for user_id, email in rows.all()}
    rows = await db.execute(select(Group.id, Group.name).where(func.lower(Group.name).in_(names)))
    groups = {_key(name): group_id for group_id, name in rows.all()}
    return users, groups


async def _row(db: AsyncSession, organization_id: uuid.UUID, kind: str, key: str) -> OrganizationAssetOwner | None:
    return (
        await db.execute(
            select(OrganizationAssetOwner).where(
                OrganizationAssetOwner.organization_id == organization_id,
                OrganizationAssetOwner.subject_kind == kind,
                OrganizationAssetOwner.subject_key == key,
            )
        )
    ).scalar_one_or_none()


async def set_owner(
    db: AsyncSession,
    organization_id: uuid.UUID,
    kind: str,
    key: str,
    owner: OwnerRef | None,
    *,
    actor: str,
) -> OrganizationAssetOwner | None:
    """A person sets (or, with ``None``, clears) the owner of an asset or a group; the row, ``None`` when cleared."""
    row = await _row(db, organization_id, kind, key)
    if owner is None:
        if row is not None:
            await db.delete(row)
            await db.flush()
        return None
    if row is None:
        row = OrganizationAssetOwner(organization_id=organization_id, subject_kind=kind, subject_key=key)
        db.add(row)
    row.owner_user_id, row.owner_group_id = owner.user_id, owner.group_id
    row.origin, row.suggested_by, row.unresolved = BY_PERSON, "", ""
    row.set_by = actor[:120]
    await db.flush()
    return row


async def suggest_owner(
    db: AsyncSession,
    organization_id: uuid.UUID,
    kind: str,
    key: str,
    text: str,
    *,
    source: str,
) -> OrganizationAssetOwner | None:
    """A sync *source* suggests an owner *text*: applied when it names a user or a group, else kept unresolved.

    Never over an owner a person set (that row is answered unchanged); an empty
    text changes nothing.
    """
    text = str(text or "").strip()[:200]
    row = await _row(db, organization_id, kind, key)
    if not text or (row is not None and row.origin == BY_PERSON):
        return row
    users, groups = await lookup(db, [text])
    owner = match_text(text, users, groups)
    if row is None:
        row = OrganizationAssetOwner(organization_id=organization_id, subject_kind=kind, subject_key=key)
        db.add(row)
    row.owner_user_id = owner.user_id if owner else None
    row.owner_group_id = owner.group_id if owner else None
    row.origin, row.suggested_by = BY_SUGGESTION, source[:80]
    row.unresolved = "" if owner else text
    row.set_by = source[:120]
    await db.flush()
    return row


def _ref(row: OrganizationAssetOwner) -> OwnerRef | None:
    if row.owner_group_id is not None:
        return OwnerRef(group_id=row.owner_group_id)
    if row.owner_user_id is not None:
        return OwnerRef(user_id=row.owner_user_id)
    return None


async def default_owner_ref(db: AsyncSession, organization_id: uuid.UUID | None) -> OwnerRef | None:
    """The instance default case owner (#4963) as a user or group; ``None`` when unset or unmatched."""
    from app.services import ctem_case_owner

    text = await ctem_case_owner.default_owner(db, organization_id)
    if not text:
        return None
    users, groups = await lookup(db, [text])
    return match_text(text, users, groups)


async def effective_owners(
    db: AsyncSession, organization_id: uuid.UUID, asset_ids: Sequence[uuid.UUID]
) -> dict[uuid.UUID, EffectiveOwner]:
    """The effective owner of each canonical asset of *asset_ids* (asset > smallest owned group > default)."""
    from app.models.organization_asset import OrganizationAsset
    from app.models.organization_asset_record import (
        OrganizationAssetGroup,
        OrganizationAssetGroupMember,
        OrganizationAssetRecord,
    )
    from app.services.organization_asset_records import group_member_counts

    ids = list(dict.fromkeys(asset_ids))
    if not ids:
        return {}
    keys: dict[uuid.UUID, str] = {
        asset_id: str(key)
        for asset_id, key in (
            await db.execute(
                select(OrganizationAsset.id, OrganizationAsset.canonical_key).where(
                    OrganizationAsset.organization_id == organization_id, OrganizationAsset.id.in_(ids)
                )
            )
        ).all()
    }
    group_names: dict[uuid.UUID, str] = {}
    groups_of: dict[uuid.UUID, set[uuid.UUID]] = {}
    for asset_id, group_id, name in (
        await db.execute(
            select(OrganizationAssetRecord.asset_id, OrganizationAssetGroup.id, OrganizationAssetGroup.name)
            .join(OrganizationAssetGroupMember, OrganizationAssetGroupMember.record_id == OrganizationAssetRecord.id)
            .join(OrganizationAssetGroup, OrganizationAssetGroup.id == OrganizationAssetGroupMember.group_id)
            .where(
                OrganizationAssetRecord.organization_id == organization_id, OrganizationAssetRecord.asset_id.in_(ids)
            )
        )
    ).all():
        groups_of.setdefault(asset_id, set()).add(group_id)
        group_names[group_id] = str(name)
    subjects = [("asset", k) for k in keys.values()] + [("asset_group", str(g)) for g in group_names]
    owners: dict[tuple[str, str], OwnerRef | None] = {}
    if subjects:
        for row in (
            await db.execute(
                select(OrganizationAssetOwner).where(
                    OrganizationAssetOwner.organization_id == organization_id,
                    OrganizationAssetOwner.subject_key.in_([k for _, k in subjects]),
                )
            )
        ).scalars():
            owners[(row.subject_kind, row.subject_key)] = _ref(row)
    sizes = await group_member_counts(db, organization_id) if group_names else {}
    default = await default_owner_ref(db, organization_id)
    out: dict[uuid.UUID, EffectiveOwner] = {}
    for asset_id in ids:
        groups = [
            GroupOwner(g, group_names[g], sizes.get(g, 0), owners.get(("asset_group", str(g))))
            for g in groups_of.get(asset_id, ())
        ]
        key = keys.get(asset_id)
        own = owners.get(("asset", key)) if key else None
        out[asset_id] = pick_owner(own, groups, default)
    return out


async def unresolved_owners(db: AsyncSession, organization_id: uuid.UUID, *, limit: int = 200) -> list[dict[str, Any]]:
    """The suggested owner texts no user or group matched, for an administrator to map."""
    rows = (
        await db.execute(
            select(OrganizationAssetOwner)
            .where(OrganizationAssetOwner.organization_id == organization_id, OrganizationAssetOwner.unresolved != "")
            .order_by(OrganizationAssetOwner.unresolved, OrganizationAssetOwner.subject_key)
            .limit(limit)
        )
    ).scalars()
    return [
        {
            "subject_kind": r.subject_kind,
            "subject_key": r.subject_key,
            "text": r.unresolved,
            "suggested_by": r.suggested_by,
        }
        for r in rows
    ]
