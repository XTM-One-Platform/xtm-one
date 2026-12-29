# SPDX-License-Identifier: Apache-2.0

"""The CTEM owner of an asset: an XTM One user or group, set or inherited (#5150, slice 1 of #5147; named #5583).

The CTEM owner is what case routing reads (case owner, decision cards, ticket
queue). It is not the asset owner (``fields.asset_owner``, #5583): the person or
group accountable for the asset, an inventory identity or free text, shown and
given to the agents but never read to route.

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
from app.services.inventory.source_catalog import INVENTORY_SOURCES
from app.services.organization.profile import DEVICE_USER_SOURCES as _DEVICE_USER_SOURCES

#: Where an effective owner comes from.
FROM_ASSET = "asset"
FROM_GROUP = "asset_group"
FROM_DEFAULT = "default"
#: Who set an owner row.
BY_PERSON = "person"
BY_SUGGESTION = "suggestion"
#: A suggestion an administrator dismissed (#5393): kept out of the list until its source suggests another text.
BY_DISMISSED = "dismissed"
#: Record sources whose person is the device user (endpoint managers, EDRs): never an owner.
DEVICE_USER_SOURCES: frozenset[str] = _DEVICE_USER_SOURCES
#: Record sources a person writes: their owner text is set from the inventory, never suggested.
HAND_SOURCES: frozenset[str] = frozenset({"manual", "csv", "api"})
#: Suite platforms XTM One pushes its assets to and reads them back from (#5583): what they answer may be what
#: they were sent, so a name of theirs that matches no user or team is never kept as a suggestion to map.
ECHO_SOURCES: frozenset[str] = frozenset(source.key for source in INVENTORY_SOURCES if source.echoes_owners)


def _key(value: object) -> str:
    return " ".join(str(value or "").split()).casefold()


def text_key(value: object) -> str:
    """An owner text compared across sources: a stored field object reads its value, spaces and case folded."""
    if isinstance(value, Mapping):
        value = value.get("value")
    return _key(value)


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
    #: What the asset resolves to once its own owner is removed (``FROM_ASSET`` only, #5152 UX r1 B2): the
    #: inherited group owner, else the default case owner, else ``None``.
    fallback: EffectiveOwner | None = None

    def as_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "owner": self.owner.as_dict() if self.owner is not None else None,
            "origin": self.origin,
            "via_group": (
                {"id": str(self.via_group.group_id), "name": self.via_group.name} if self.via_group else None
            ),
            "contributors": [c.as_dict() for c in self.contributors],
        }
        if self.origin == FROM_ASSET:
            out["fallback"] = self.fallback.as_dict() if self.fallback is not None and self.fallback.owner else None
        return out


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
        fallback = pick_owner(None, owned, default)
        return EffectiveOwner(asset_owner, FROM_ASSET, None, _contributors(owned, asset_owner), fallback)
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
    rows = await suggest_owners(db, organization_id, kind, [(key, text, source)])
    return rows.get(key)


async def suggest_owners(
    db: AsyncSession,
    organization_id: uuid.UUID,
    kind: str,
    suggestions: Iterable[tuple[str, str, str]],
) -> dict[str, OrganizationAssetOwner]:
    """Apply a batch of ``(key, text, source)`` suggestions as :func:`suggest_owner` does, in a fixed number of queries.

    The distinct texts are matched in one :func:`lookup`, the existing owner
    rows of the keys are loaded in one query, and the changes are flushed once.
    When a key appears more than once, its last suggestion wins. Answers the
    owner row of each key that has one.
    """
    wanted: dict[str, tuple[str, str]] = {}
    for key, text, source in suggestions:
        wanted[str(key)] = (str(text or "").strip()[:200], str(source or ""))
    if not wanted:
        return {}
    existing: dict[str, OrganizationAssetOwner] = {
        row.subject_key: row
        for row in (
            await db.execute(
                select(OrganizationAssetOwner).where(
                    OrganizationAssetOwner.organization_id == organization_id,
                    OrganizationAssetOwner.subject_kind == kind,
                    OrganizationAssetOwner.subject_key.in_(sorted(wanted)),
                )
            )
        ).scalars()
    }
    todo = {
        key: (text, source)
        for key, (text, source) in wanted.items()
        if text and not (key in existing and existing[key].origin == BY_PERSON)
    }
    if not todo:
        return existing
    users, groups = await lookup(db, [text for text, _ in todo.values()])
    for key, (text, source) in todo.items():
        owner = match_text(text, users, groups)
        row = existing.get(key)
        if row is not None and row.origin == BY_DISMISSED and owner is None and _key(row.unresolved) == _key(text):
            # A dismissal holds while the source suggests the same text (#5393); another text, or a match, lifts it.
            continue
        if owner is None and source.strip().lower() in ECHO_SOURCES:
            # A suite platform's name that maps to nobody is not one to map (#5583): it is often the device user
            # XTM One pushed there. It stays the asset owner text; an earlier unresolved echo row is cleared.
            if (
                row is not None
                and row.origin == BY_SUGGESTION
                and row.owner_user_id is None
                and row.owner_group_id is None
            ):
                await db.delete(row)
                existing.pop(key, None)
            continue
        if row is None:
            row = OrganizationAssetOwner(organization_id=organization_id, subject_kind=kind, subject_key=key)
            db.add(row)
            existing[key] = row
        row.owner_user_id = owner.user_id if owner else None
        row.owner_group_id = owner.group_id if owner else None
        row.origin, row.suggested_by = BY_SUGGESTION, source[:80]
        row.unresolved = "" if owner else text
        row.set_by = source[:120]
    await db.flush()
    return existing


def _ref(row: OrganizationAssetOwner) -> OwnerRef | None:
    if row.owner_group_id is not None:
        return OwnerRef(group_id=row.owner_group_id)
    if row.owner_user_id is not None:
        return OwnerRef(user_id=row.owner_user_id)
    return None


def live_refs(
    refs: Mapping[tuple[str, str], OwnerRef | None],
    active_users: Iterable[uuid.UUID],
    groups: Iterable[uuid.UUID],
) -> dict[tuple[str, str], OwnerRef | None]:
    """The owner refs whose user is active or whose group exists (pure); a dangling one reads as unset.

    There is no foreign key to users or groups: a deleted or deactivated
    account, or a removed group, is skipped here so the asset falls through to
    its next owned group or the default owner.
    """
    users_ok, groups_ok = set(active_users), set(groups)
    out: dict[tuple[str, str], OwnerRef | None] = {}
    for subject, ref in refs.items():
        if ref is None:
            out[subject] = None
        elif ref.group_id is not None:
            out[subject] = ref if ref.group_id in groups_ok else None
        else:
            out[subject] = ref if ref.user_id in users_ok else None
    return out


async def _resolvable(db: AsyncSession, refs: Iterable[OwnerRef | None]) -> tuple[set[uuid.UUID], set[uuid.UUID]]:
    """The active users and existing groups among *refs*, one query each."""
    from app.models.group import Group
    from app.models.user import User

    user_ids = {r.user_id for r in refs if r is not None and r.group_id is None and r.user_id is not None}
    group_ids = {r.group_id for r in refs if r is not None and r.group_id is not None}
    users: set[uuid.UUID] = set()
    groups: set[uuid.UUID] = set()
    if user_ids:
        users = set(
            (await db.execute(select(User.id).where(User.id.in_(sorted(user_ids)), User.is_active.is_(True)))).scalars()
        )
    if group_ids:
        groups = set((await db.execute(select(Group.id).where(Group.id.in_(sorted(group_ids))))).scalars())
    return users, groups


async def owner_labels(db: AsyncSession, refs: Iterable[OwnerRef | None]) -> dict[OwnerRef, dict[str, Any]]:
    """The name each owner ref is shown by (#5152): a user's full name and email, a group's name and member count.

    One query per kind; a ref whose user or group no longer exists is absent (the reader shows no name).
    """
    from app.models.group import Group, GroupMember
    from app.models.user import User

    wanted = [r for r in dict.fromkeys(refs) if r is not None]
    user_ids = sorted({r.user_id for r in wanted if r.group_id is None and r.user_id is not None})
    group_ids = sorted({r.group_id for r in wanted if r.group_id is not None})
    out: dict[OwnerRef, dict[str, Any]] = {}
    if user_ids:
        for user_id, full_name, email in (
            await db.execute(select(User.id, User.full_name, User.email).where(User.id.in_(user_ids)))
        ).all():
            out[OwnerRef(user_id=user_id)] = {"name": str(full_name or email), "email": str(email)}
    if group_ids:
        counts: dict[uuid.UUID, int] = {
            gid: int(n)
            for gid, n in (
                await db.execute(
                    select(GroupMember.group_id, func.count())
                    .where(GroupMember.group_id.in_(group_ids))
                    .group_by(GroupMember.group_id)
                )
            ).all()
        }
        for group_id, name in (await db.execute(select(Group.id, Group.name).where(Group.id.in_(group_ids)))).all():
            out[OwnerRef(group_id=group_id)] = {"name": str(name), "members": int(counts.get(group_id, 0))}
    return out


def labelled(
    owner: Mapping[str, Any] | None, labels: Mapping[tuple[str, str], Mapping[str, Any]]
) -> dict[str, Any] | None:
    """An owner dict (``{kind, id}``) with its label fields added (pure); ``None`` stays ``None``."""
    if owner is None:
        return None
    return {**owner, **labels.get((str(owner["kind"]), str(owner["id"])), {})}


async def labelled_owners(db: AsyncSession, found: Mapping[uuid.UUID, EffectiveOwner]) -> dict[str, dict[str, Any]]:
    """Each effective owner as the API answers it (#5152): owner and contributors with their names."""
    refs = [e.owner for e in found.values()] + [c for e in found.values() for c in e.contributors]
    refs += [e.fallback.owner for e in found.values() if e.fallback is not None]
    labels = {(ref.kind, str(ref.as_dict()["id"])): value for ref, value in (await owner_labels(db, refs)).items()}
    out: dict[str, dict[str, Any]] = {}
    for asset_id, effective in found.items():
        item = effective.as_dict()
        item["owner"] = labelled(item["owner"], labels)
        item["contributors"] = [labelled(c, labels) for c in item["contributors"]]
        if item.get("fallback"):
            item["fallback"]["owner"] = labelled(item["fallback"]["owner"], labels)
            item["fallback"]["contributors"] = [labelled(c, labels) for c in item["fallback"]["contributors"]]
        out[str(asset_id)] = item
    return out


async def group_owner(db: AsyncSession, organization_id: uuid.UUID, group_id: uuid.UUID) -> dict[str, Any] | None:
    """The owner set on one asset group, with its name (#5152); ``None`` when unset or no longer resolvable."""
    row = await _row(db, organization_id, FROM_GROUP, str(group_id))
    ref = _ref(row) if row is not None else None
    if ref is None:
        return None
    users_ok, groups_ok = await _resolvable(db, [ref])
    live = live_refs({(FROM_GROUP, str(group_id)): ref}, users_ok, groups_ok)[(FROM_GROUP, str(group_id))]
    if live is None:
        return None
    labels = await owner_labels(db, [live])
    return {**live.as_dict(), **labels.get(live, {}), "origin": row.origin if row is not None else BY_PERSON}


async def group_owners(
    db: AsyncSession, organization_id: uuid.UUID, group_ids: Iterable[uuid.UUID]
) -> dict[str, dict[str, Any] | None]:
    """The owner set on each asset group, with its name (#5310), keyed by group id; ``None`` when unset or gone.

    The batched :func:`group_owner` of a list page: one query for the rows, one per kind for the names. Every id
    asked is answered, so a group with no owner reads ``None`` and never falls back to a synced text.
    """
    keys = sorted({str(g) for g in group_ids})
    if not keys:
        return {}
    rows = (
        await db.execute(
            select(OrganizationAssetOwner).where(
                OrganizationAssetOwner.organization_id == organization_id,
                OrganizationAssetOwner.subject_kind == FROM_GROUP,
                OrganizationAssetOwner.subject_key.in_(keys),
            )
        )
    ).scalars()
    by_key = {row.subject_key: row for row in rows}
    refs = {(FROM_GROUP, key): _ref(by_key[key]) if key in by_key else None for key in keys}
    users_ok, groups_ok = await _resolvable(db, refs.values())
    live = live_refs(refs, users_ok, groups_ok)
    labels = await owner_labels(db, live.values())
    out: dict[str, dict[str, Any] | None] = {}
    for key in keys:
        ref = live[(FROM_GROUP, key)]
        out[key] = None if ref is None else {**ref.as_dict(), **labels.get(ref, {}), "origin": by_key[key].origin}
    return out


async def default_owner_ref(db: AsyncSession, organization_id: uuid.UUID | None) -> OwnerRef | None:
    """The instance default case owner (#4963) as a user or group; ``None`` when unset or unmatched."""
    from app.services.ctem.cases import case_owner as ctem_case_owner

    text = await ctem_case_owner.default_owner(db, organization_id)
    if not text:
        return None
    users, groups = await lookup(db, [text])
    return match_text(text, users, groups)


@dataclass
class OwnerReads:
    """The reads every case of one owner pass shares, by organization, each filled by its first reader (#6596).

    They scan every group of the organization: read again for each case, they took most of the pass.
    """

    #: The distinct assets of each group (``asset_records.group_member_counts``).
    sizes: dict[uuid.UUID, dict[uuid.UUID, int]] = field(default_factory=dict)
    #: How many records of each category each group holds.
    categories: dict[uuid.UUID, dict[uuid.UUID, dict[str, int]]] = field(default_factory=dict)
    #: The instance default owner (:func:`default_owner_ref`).
    defaults: dict[uuid.UUID, OwnerRef | None] = field(default_factory=dict)


async def effective_owners(
    db: AsyncSession,
    organization_id: uuid.UUID,
    asset_ids: Sequence[uuid.UUID],
    *,
    exclude: Mapping[uuid.UUID, Iterable[uuid.UUID]] | None = None,
    reads: OwnerReads | None = None,
) -> dict[uuid.UUID, EffectiveOwner]:
    """The effective owner of each canonical asset of *asset_ids* (asset > smallest owned group > default).

    *exclude* names, per asset, the groups it never inherits an owner from (the case routing's
    #5114 rule: a web application in a dynamic endpoints group is not the hosts' owner's).
    *reads* are the organization's reads a pass over many cases shares; ``None`` reads them for this call.
    """
    from app.models.organization_asset import OrganizationAsset
    from app.models.organization_asset_record import (
        OrganizationAssetGroup,
        OrganizationAssetGroupMember,
        OrganizationAssetRecord,
    )
    from app.services.inventory.asset_records import group_member_counts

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
        users_ok, groups_ok = await _resolvable(db, owners.values())
        owners = live_refs(owners, users_ok, groups_ok)
    shared = reads if reads is not None else OwnerReads()
    if group_names and organization_id not in shared.sizes:
        shared.sizes[organization_id] = await group_member_counts(db, organization_id)
    sizes = shared.sizes.get(organization_id, {})
    if organization_id not in shared.defaults:
        shared.defaults[organization_id] = await default_owner_ref(db, organization_id)
    default = shared.defaults[organization_id]
    out: dict[uuid.UUID, EffectiveOwner] = {}
    skipped = {a: set(gs) for a, gs in (exclude or {}).items()}
    for asset_id in ids:
        groups = [
            GroupOwner(g, group_names[g], sizes.get(g, 0), owners.get(("asset_group", str(g))))
            for g in groups_of.get(asset_id, ())
            if g not in skipped.get(asset_id, ())
        ]
        key = keys.get(asset_id)
        own = owners.get(("asset", key)) if key else None
        out[asset_id] = pick_owner(own, groups, default)
    return out


#: The orders the unresolved owners list takes (the table's sortable columns).
UNRESOLVED_SORTS: tuple[str, ...] = ("text", "subject", "source", "kind")
#: The most rows one page of the unresolved owners list answers.
UNRESOLVED_MAX_PAGE = 200


def _like(term: str) -> str:
    escaped = term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def _unresolved_query(
    organization_id: uuid.UUID,
    *,
    q: str = "",
    sources: Sequence[str] = (),
    kinds: Sequence[str] = (),
    dismissed: bool = False,
) -> tuple[Any, Any, Any, Any]:
    """The unresolved suggestions of live subjects, searched then filtered (#5393).

    Answers ``(filtered, searched, subject_id, subject_name)``: the select of every match, the same before the source
    and kind filters (the facets count it), and the subject id and name columns. *dismissed* lists the dismissed
    suggestions instead of the open ones.
    """
    from sqlalchemy import String, and_, cast, or_

    from app.models.organization_asset import OrganizationAsset
    from app.models.organization_asset_record import OrganizationAssetGroup

    owner = OrganizationAssetOwner
    asset_id = OrganizationAsset.id
    group_key = cast(OrganizationAssetGroup.id, String)
    subject_id = func.coalesce(cast(asset_id, String), group_key)
    subject_name = func.coalesce(OrganizationAsset.name, OrganizationAssetGroup.name)
    joined = (
        select(owner)
        # Explicit, so the counts and the page keep the owner table as the left side of the joins.
        .select_from(owner)
        .outerjoin(
            OrganizationAsset,
            and_(
                owner.subject_kind == "asset",
                OrganizationAsset.organization_id == organization_id,
                OrganizationAsset.canonical_key == owner.subject_key,
            ),
        )
        .outerjoin(
            OrganizationAssetGroup,
            and_(
                owner.subject_kind == FROM_GROUP,
                OrganizationAssetGroup.organization_id == organization_id,
                group_key == owner.subject_key,
            ),
        )
        .where(
            owner.organization_id == organization_id,
            owner.unresolved != "",
            owner.origin == BY_DISMISSED if dismissed else owner.origin != BY_DISMISSED,
            or_(asset_id.is_not(None), OrganizationAssetGroup.id.is_not(None)),
        )
    )
    term = " ".join(str(q or "").split())
    if term:
        pattern = _like(term)
        joined = joined.where(
            or_(owner.unresolved.ilike(pattern, escape="\\"), subject_name.ilike(pattern, escape="\\"))
        )
    searched = joined
    if sources:
        joined = joined.where(owner.suggested_by.in_(list(sources)))
    if kinds:
        joined = joined.where(owner.subject_kind.in_(list(kinds)))
    return joined, searched, subject_id, subject_name


async def unresolved_owners(
    db: AsyncSession,
    organization_id: uuid.UUID,
    *,
    offset: int = 0,
    limit: int = 50,
    q: str = "",
    sort: str = "text",
    direction: str = "asc",
    sources: Sequence[str] = (),
    kinds: Sequence[str] = (),
    dismissed: bool = False,
) -> dict[str, Any]:
    """One page of the suggested owner texts no user or group matched, for an administrator to map (#5393).

    Only the suggestions whose asset or asset group still exists are listed: a suggestion of a subject that is gone
    has nothing to map. The page is searched (the text and the subject's name), filtered by source
    (``suggested_by``) and by subject kind, sorted by *sort* (:data:`UNRESOLVED_SORTS`) and paged on the server;
    ``total`` counts every match and ``facets`` the matches of the search per source and per kind, so the table's
    filters offer what is there. Each row names its subject (#5152): ``subject_id`` (what the inventory opens and the
    owner write takes) and ``subject_name``. A dismissed suggestion is listed only with *dismissed* (the "Show
    dismissed" view); ``dismissed_total`` counts them all, whatever the search.
    """
    owner = OrganizationAssetOwner
    joined, searched, subject_id, subject_name = _unresolved_query(
        organization_id, q=q, sources=sources, kinds=kinds, dismissed=dismissed
    )
    total = int((await db.execute(select(func.count()).select_from(joined.subquery()))).scalar_one())
    every_dismissed, _, _, _ = _unresolved_query(organization_id, dismissed=True)
    dismissed_total = int((await db.execute(select(func.count()).select_from(every_dismissed.subquery()))).scalar_one())
    facets: dict[str, dict[str, int]] = {"source": {}, "kind": {}}
    for column, name in ((owner.suggested_by, "source"), (owner.subject_kind, "kind")):
        rows = await db.execute(searched.with_only_columns(column, func.count()).group_by(column))
        facets[name] = {str(value): int(count) for value, count in rows.all()}

    order_column = {
        "text": func.lower(owner.unresolved),
        "subject": func.lower(subject_name),
        "source": owner.suggested_by,
        "kind": owner.subject_kind,
    }.get(sort if sort in UNRESOLVED_SORTS else "text", func.lower(owner.unresolved))
    ordered = order_column.desc() if direction == "desc" else order_column.asc()
    page = await db.execute(
        joined.with_only_columns(
            owner.subject_kind, owner.subject_key, subject_id, subject_name, owner.unresolved, owner.suggested_by
        )
        .order_by(ordered, owner.subject_kind, owner.subject_key)
        .offset(max(0, int(offset)))
        .limit(max(1, min(int(limit), UNRESOLVED_MAX_PAGE)))
    )
    items = [
        {
            "subject_kind": kind,
            "subject_key": key,
            "subject_id": str(sid),
            "subject_name": str(name or ""),
            "text": text,
            "suggested_by": source,
        }
        for kind, key, sid, name, text, source in page.all()
    ]
    return {"items": items, "total": total, "facets": facets, "dismissed_total": dismissed_total}


#: The most suggestions one bulk write names one by one (a selection past it is sent as "every match").
UNRESOLVED_MAX_BULK = 1000


async def unresolved_subjects(
    db: AsyncSession,
    organization_id: uuid.UUID,
    *,
    subjects: Sequence[tuple[str, str]] | None = None,
    q: str = "",
    sources: Sequence[str] = (),
    kinds: Sequence[str] = (),
    dismissed: bool = False,
) -> list[tuple[str, str]]:
    """The ``(subject_kind, subject_key)`` of the suggestions a bulk action covers (#5393).

    *subjects* names them (a selection), kept only when they are listed now; ``None`` takes every match of the
    search and the filters, as the table shows them. Open suggestions, or the dismissed ones with *dismissed*.
    """
    from sqlalchemy import tuple_

    owner = OrganizationAssetOwner
    joined, _, _, _ = _unresolved_query(
        organization_id,
        q="" if subjects is not None else q,
        sources=() if subjects is not None else sources,
        kinds=() if subjects is not None else kinds,
        dismissed=dismissed,
    )
    if subjects is not None:
        wanted = list(dict.fromkeys((str(k), str(s)) for k, s in subjects))[:UNRESOLVED_MAX_BULK]
        if not wanted:
            return []
        joined = joined.where(tuple_(owner.subject_kind, owner.subject_key).in_(wanted))
    rows = await db.execute(joined.with_only_columns(owner.subject_kind, owner.subject_key))
    return [(str(kind), str(key)) for kind, key in rows.all()]


async def dismiss_unresolved(
    db: AsyncSession, organization_id: uuid.UUID, subjects: Sequence[tuple[str, str]], *, actor: str, reason: str = ""
) -> int:
    """Dismiss the open suggestions of *subjects* (#5393): they leave the list, the text kept; answer how many.

    The dismissal holds until the source suggests another text for the subject, or a text that matches an account or
    a team (:func:`suggest_owners`); :func:`restore_unresolved` brings it back. *reason* is kept in ``set_by``.
    """
    return await _move_unresolved(
        db, organization_id, subjects, BY_SUGGESTION, BY_DISMISSED, (f"{actor}: {reason}" if reason else actor)
    )


async def restore_unresolved(
    db: AsyncSession, organization_id: uuid.UUID, subjects: Sequence[tuple[str, str]], *, actor: str
) -> int:
    """Put dismissed suggestions of *subjects* back in the list (#5393); answer how many."""
    return await _move_unresolved(db, organization_id, subjects, BY_DISMISSED, BY_SUGGESTION, actor)


async def _move_unresolved(
    db: AsyncSession,
    organization_id: uuid.UUID,
    subjects: Sequence[tuple[str, str]],
    before: str,
    after: str,
    set_by: str,
) -> int:
    from sqlalchemy import tuple_, update

    owner = OrganizationAssetOwner
    wanted = list(dict.fromkeys((str(k), str(s)) for k, s in subjects))
    moved = 0
    for start in range(0, len(wanted), UNRESOLVED_MAX_BULK):
        chunk = wanted[start : start + UNRESOLVED_MAX_BULK]
        result = await db.execute(
            update(owner)
            .where(
                owner.organization_id == organization_id,
                owner.origin == before,
                owner.unresolved != "",
                tuple_(owner.subject_kind, owner.subject_key).in_(chunk),
            )
            .values(origin=after, set_by=set_by[:120], updated_at=func.now())
            .execution_options(synchronize_session=False)
        )
        moved += int(getattr(result, "rowcount", 0) or 0)
    return moved


async def set_owners(
    db: AsyncSession,
    organization_id: uuid.UUID,
    subjects: Sequence[tuple[str, str]],
    owner: OwnerRef,
    *,
    actor: str,
) -> int:
    """A person sets one owner on several assets and groups at once (#5393, the bulk Set owner); answer how many."""
    count = 0
    for kind, key in dict.fromkeys((str(k), str(s)) for k, s in subjects):
        await set_owner(db, organization_id, kind, key, owner, actor=actor)
        count += 1
    return count


#: ``suggested_by`` of a person's owner that followed its asset into another one (#6627), with the key it came from.
CARRIED = "carried:"


async def follow_assets(db: AsyncSession, organization_id: uuid.UUID, moved: Mapping[str, str]) -> None:
    """The owner a person set on an asset that joined another one follows it there (#6627).

    *moved*: the canonical key that is gone -> the key of the asset its records are in now. The owner a person set
    on that asset itself is never replaced; between several, the one set last wins. The old row stays: when the
    records part again its asset has its key and its owner back, and the copy it left is dropped.
    """
    from sqlalchemy import delete, func
    from sqlalchemy.orm import aliased

    from app.models.organization_asset import OrganizationAsset

    owner = OrganizationAssetOwner
    first = aliased(OrganizationAssetOwner)
    back = (
        select(OrganizationAsset.id)
        .join(
            first,
            (first.organization_id == OrganizationAsset.organization_id)
            & (first.subject_kind == "asset")
            & (first.subject_key == OrganizationAsset.canonical_key),
        )
        .where(
            OrganizationAsset.organization_id == organization_id,
            OrganizationAsset.canonical_key != owner.subject_key,
            owner.suggested_by == func.concat(CARRIED, OrganizationAsset.canonical_key),
        )
        .exists()
    )
    await db.execute(
        delete(owner)
        .where(
            owner.organization_id == organization_id,
            owner.subject_kind == "asset",
            owner.suggested_by.startswith(CARRIED),
            back,
        )
        .execution_options(synchronize_session=False)
    )
    wanted = sorted({key for old, new in moved.items() if old != new for key in (old, new)})
    rows: dict[str, OrganizationAssetOwner] = {}
    for start in range(0, len(wanted), 1000):
        for row in (
            await db.execute(
                select(owner)
                .where(
                    owner.organization_id == organization_id,
                    owner.subject_kind == "asset",
                    owner.subject_key.in_(wanted[start : start + 1000]),
                )
                .execution_options(populate_existing=True)
            )
        ).scalars():
            rows[row.subject_key] = row
    left = [(rows[old], new) for old, new in moved.items() if old != new and old in rows]
    for row, new in sorted(left, key=lambda pair: (pair[0].updated_at, pair[0].subject_key), reverse=True):
        held = rows.get(new)
        if row.origin != BY_PERSON or (held is not None and held.origin == BY_PERSON):
            continue
        if held is None:
            held = OrganizationAssetOwner(organization_id=organization_id, subject_kind="asset", subject_key=new)
            db.add(held)
            rows[new] = held
        held.owner_user_id, held.owner_group_id = row.owner_user_id, row.owner_group_id
        held.origin, held.unresolved, held.set_by = BY_PERSON, "", row.set_by
        held.suggested_by = row.suggested_by if row.suggested_by.startswith(CARRIED) else f"{CARRIED}{row.subject_key}"
    await db.flush()


async def drop_gone_subjects(
    db: AsyncSession,
    organization_id: uuid.UUID,
    *,
    asset_keys: Iterable[str] | None = None,
    group_keys: Iterable[str] | None = None,
) -> int:
    """Delete the owner rows of assets and asset groups that no longer exist (#5393); answer how many.

    Owner rows carry no foreign key to their subject (an asset's ``canonical_key``, a group's id): when a re-match
    folds an asset into another, a sync removes it, or a group is deleted, its row would stay behind and its
    suggestion would be listed for nobody to map. *asset_keys* and *group_keys* scope the check to the subjects a
    write may have removed; ``None`` checks every row of that kind of the organization, an empty list none.
    An asset's owner a person set is kept (a rebuild gives the asset back its key); a suggestion (dismissed or not)
    and every owner of a deleted group go.
    """
    from sqlalchemy import String, cast, delete, exists

    from app.models.organization_asset import OrganizationAsset
    from app.models.organization_asset_record import OrganizationAssetGroup

    owner = OrganizationAssetOwner
    removed = 0
    scopes: list[tuple[str, list[str] | None]] = [
        ("asset", None if asset_keys is None else sorted({str(k) for k in asset_keys if k})),
        (FROM_GROUP, None if group_keys is None else sorted({str(k) for k in group_keys if k})),
    ]
    for kind, keys in scopes:
        if keys is not None and not keys:
            continue
        if kind == "asset":
            alive = exists().where(
                OrganizationAsset.organization_id == organization_id,
                OrganizationAsset.canonical_key == owner.subject_key,
            )
            extra = [owner.origin != BY_PERSON]
        else:
            alive = exists().where(
                OrganizationAssetGroup.organization_id == organization_id,
                cast(OrganizationAssetGroup.id, String) == owner.subject_key,
            )
            extra = []
        chunks: list[list[str] | None] = (
            [None] if keys is None else [keys[start : start + 1000] for start in range(0, len(keys), 1000)]
        )
        for chunk in chunks:
            statement = delete(owner).where(
                owner.organization_id == organization_id, owner.subject_kind == kind, ~alive, *extra
            )
            if chunk is not None:
                statement = statement.where(owner.subject_key.in_(chunk))
            result = await db.execute(statement.execution_options(synchronize_session=False))
            removed += int(getattr(result, "rowcount", 0) or 0)
    return removed
