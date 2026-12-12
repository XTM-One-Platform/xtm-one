# SPDX-License-Identifier: Apache-2.0

"""The owner a CTEM case is routed to (#1736 slice 3, #2452, #2560).

Three roles, kept apart (#2560):

- the case owner does the fix: the owner of the asset group the affected
  assets belong to;
- the accountable person decides and accepts the risk: the owner of the
  primary asset the case reaches;
- the device user (the ``owner`` of an asset record, which an endpoint source
  such as Intune fills with the employee using the device) is informed only,
  never the case owner.

The owner comes, in order:

1. the asset group owner. A case whose assets span several groups takes the
   owner of the group holding the most affected assets (ties: the group name);
   the owners of the other groups are recorded as contributors. A record of a
   kind the group's other members are not (a web application in a dynamic
   endpoints group) never counts for that group (#5114, :func:`foreign_member`);
2. the owner of a primary asset the case reaches (an inventory link of an
   affected record or group, or a ``primary_asset`` scope source of the
   signal), the one reached by the most affected assets first;
3. the instance default case owner (#4963): the ``case_default_owner`` of the
   organization profile, set in the CTEM settings, else the
   ``CTEM_CASE_DEFAULT_OWNER`` environment variable that seeds it; an email or
   a platform group name, resolved like an asset group owner (a group is a team);
4. the person who decides CTEM (#2452): the active members of the groups
   granting ``decide`` with notify on, else the active administrators; the
   seed account (``ADMIN_EMAIL``) only when it is the sole candidate. Of
   several, the first by account creation, then id. When exactly one group
   grants ``decide`` with notify on, the case is that group's, as a team (#4963);
5. else none (an instance with no active administrator).

An owner is a platform account: an owner text is matched to an active user by
email, case-insensitive. An owner text that names a platform group (its name,
case-insensitive) with an active member is a team owner (#2577): the case is
the team's (``ctem_cases.owner_group_id``) and keeps a person owner, the
team's first active manager, else its first active member by account creation.
Any other name is skipped, never guessed. The reason (``asset group: All MacOS x86_64 (12 of 15 affected
assets)``, ``fallback: CTEM decider (administrator)``) is the ``reason`` of the
``owner`` case event, the contributors and the routing version its
``evidence`` (JSON), so a wrong routing is diagnosable from the case.

The owner is set at the opening by this code, never by the loop agent. The case
sweep re-routes the open cases whose owner the system set before this routing
(:func:`route_open_cases`): batched and capped, no platform event and no
notification, so no agent run per case. An ``owner`` event is written only when
the owner, the owning team or the routing reason (its basis) changes; ``ctem_cases.owner_routed`` (the routing
mark, :func:`routed_mark`) keeps a routed case out of the next pass, and a case
routed to a fallback is routed again only when its organization's owner texts
changed (:func:`owner_fingerprint`), never on a sync that rewrote the same
owners. A case a person gave an owner to, or cleared, is never touched again.

:func:`pick_route` and :func:`pick_decider` are pure (testable); the reads go
through one savepoint and never fail a case opening or a sweep.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import uuid
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

#: The scope sources of a decision that name an asset of the inventory.
ASSET_SOURCES: tuple[str, ...] = ("asset", "asset_group")
#: The scope source of a decision that names a primary asset.
PRIMARY_ASSET_SOURCE = "primary_asset"
#: Most asset names one routing looks up.
MAX_ASSETS = 1000
#: How the owner was found, the head of the reason of the ``owner`` case event.
FROM_GROUP = "asset group"
FROM_PRIMARY = "primary asset"
FROM_DEFAULT = "fallback: instance default owner"
FROM_DECIDER = "fallback: CTEM decider"
FROM_KEPT = "fallback: kept, no owner found"
#: The routing version the ``owner`` event's evidence and the case's routing mark carry.
# 3: a platform group owner text routes to that team (#2577); 4: a group of other kinds of asset never owns one (#5114);
# 5: a re-route to the same owner whose basis changed records it, so the case explains its own assets (#5125);
# 6: the assets the gate decision matched are the case's own, never the product's installs (#5145)
ROUTE_VERSION = 6
#: The routing mark of a case routed to an asset group or primary asset owner: never routed again by this version.
ROUTED = f"v{ROUTE_VERSION}"
#: The record category that says nothing of what an asset is: it never excludes a group (#5114).
UNTYPED_CATEGORY = "generic_asset"
#: Most open cases one sweep re-routes (#2560); the rest wait for the next sweep.
ROUTE_BATCH = 100
#: Most signals of one case a re-route reads its assets from (#5145; 20 left most of a large case out).
ROUTE_SIGNALS = 200


def _key(value: object) -> str:
    return " ".join(str(value or "").split()).casefold()


def _email(value: object) -> str:
    text = str(value or "").strip().lower()
    return text if "@" in text else ""


@dataclass(frozen=True)
class Candidate:
    """An asset group or a primary asset an owner may come from: its name, owner text and affected asset count."""

    name: str
    owner: str
    assets: int


@dataclass(frozen=True)
class Team:
    """A platform group an owner text names (#2577): its id, name and the person who leads its cases."""

    id: uuid.UUID
    name: str
    lead: uuid.UUID


@dataclass(frozen=True)
class Route:
    """Where a case goes: the owner (``None``: nobody), why, the contributors and the owning team (#2577)."""

    owner: uuid.UUID | None = None
    reason: str | None = None
    contributors: tuple[tuple[uuid.UUID, str], ...] = field(default_factory=tuple)
    team: Team | None = None

    def evidence(self) -> str:
        """The ``evidence`` of the ``owner`` case event: the routing version, the basis and the contributors (JSON)."""
        basis = basis_of(self.reason)
        if basis is not None and self.team is not None:
            basis = {**basis, "team": {"id": str(self.team.id), "name": self.team.name}}
        return json.dumps(
            {
                "route": ROUTE_VERSION,
                "fallback": self.fallback,
                "basis": basis,
                "contributors": [{"user_id": str(user), "via": via} for user, via in self.contributors],
            },
            sort_keys=True,
        )

    @property
    def team_id(self) -> uuid.UUID | None:
        """The owning team's group id, ``None`` when a person owns the case."""
        return self.team.id if self.team is not None else None

    @property
    def fallback(self) -> bool:
        """Whether no asset group or primary asset owner was found (a default, the decider, or kept)."""
        return not (self.reason or "").startswith((FROM_GROUP, FROM_PRIMARY))


def basis_of(reason: str | None) -> dict[str, Any] | None:
    """The basis of an owner *reason* this module wrote (pure, #2571); ``None`` for any other text.

    Reads an ``owner`` event written before the basis was stored, so every routed
    case explains its owner, never only the new ones.
    """
    text = (reason or "").strip()
    if not text:
        return None
    group = re.fullmatch(rf"{re.escape(FROM_GROUP)}: (.+) \((\d+)(?: of (\d+))? affected assets\)", text, re.S)
    if group:
        return {
            "kind": "asset_group",
            "name": group.group(1),
            "assets": int(group.group(2)),
            "affected": int(group.group(3)) if group.group(3) else None,
        }
    if text.startswith(f"{FROM_PRIMARY}: "):
        return {"kind": "primary_asset", "name": text[len(FROM_PRIMARY) + 2 :]}
    if text == FROM_DEFAULT:
        return {"kind": "default"}
    decider = re.fullmatch(
        rf"{re.escape(FROM_DECIDER)} \((decide group member|administrator)(?:, first of (\d+) by account creation)?\)",
        text,
    )
    if decider:
        return {
            "kind": "decider",
            "source": "decide_group" if decider.group(1) == "decide group member" else "administrator",
            "candidates": int(decider.group(2)) if decider.group(2) else 1,
        }
    if text == FROM_KEPT:
        return {"kind": "kept"}
    return None


def default_owner_email() -> str:
    """``CTEM_CASE_DEFAULT_OWNER`` lower-cased, ``""`` when not set: the seed of the default case owner setting."""
    return (os.environ.get("CTEM_CASE_DEFAULT_OWNER") or "").strip().lower()


def default_owner_of(stored: object) -> str:
    """The default case owner text (pure, #4963): the stored setting, else the environment variable seeding it."""
    return _key(stored) or default_owner_email()


async def default_owner(db: AsyncSession, organization_id: uuid.UUID | None) -> str:
    """The default case owner of *organization_id* (#4963): its profile's ``case_default_owner``, else the seed.

    Its own savepoint: a failed read answers the seed and never fails a case opening or a sweep.
    """
    from app.services.organization_context import current_version

    try:
        async with db.begin_nested():
            row = await current_version(db, organization_id)
    except Exception:
        logger.info("CTEM default case owner unavailable", exc_info=True)
        return default_owner_email()
    profile = getattr(row, "profile", None) or {}
    return default_owner_of(profile.get("case_default_owner") if isinstance(profile, Mapping) else None)


def asset_names(signal: Any) -> list[str]:
    """The asset names a signal names: its subject when it is an asset, then its scope's asset sources (pure)."""
    names: list[str] = []
    if getattr(signal, "subject_kind", None) == "asset":
        names.append(getattr(signal, "subject_ref", None) or "")
    names.extend(_scope_names(signal, ASSET_SOURCES))
    keys = [_key(n) for n in names]
    return list(dict.fromkeys(k for k in keys if k))[:MAX_ASSETS]


def case_signal_asset_names(signal: Any) -> list[str]:
    """The affected asset names a signal gives its case, as the case page reads them (pure, #5145).

    :func:`asset_names`, then the inventory assets the gate decision matched
    (:func:`~app.services.ctem_primary_assets.decision_assets`: ``reconcile.assets`` and the proven chain
    hops), lower-cased. A Defender signal names its host there only: without them a case of one
    desktop was routed on every install of its product.
    """
    from app.services.ctem_primary_assets import decision_assets

    decision = getattr(signal, "decision", None)
    matched = decision_assets(decision if isinstance(decision, dict) else {})
    names = [*asset_names(signal), *(_key(n) for n in matched)]
    return list(dict.fromkeys(n for n in names if n))[:MAX_ASSETS]


def primary_asset_names(signal: Any) -> list[str]:
    """The primary assets a signal's scope names (pure), lower-cased."""
    return list(dict.fromkeys(k for k in (_key(n) for n in _scope_names(signal, (PRIMARY_ASSET_SOURCE,))) if k))


def _scope_names(signal: Any, kinds: tuple[str, ...]) -> list[str]:
    decision = getattr(signal, "decision", None)
    scope = decision.get("scope") if isinstance(decision, Mapping) else None
    sources = scope.get("sources") if isinstance(scope, Mapping) else None
    return [str(s.get("name") or "") for s in sources or () if isinstance(s, Mapping) and s.get("from") in kinds]


def foreign_member(category: object, other_categories: Iterable[str]) -> bool:
    """Whether a record of *category* only lands in a group whose other members are of other kinds (pure, #5114).

    *other_categories* are the typed categories of the group's members that are not affected by the case.
    A web application in OpenAEV's dynamic "All endpoints" group (its platform "Unknown" is not empty)
    is foreign there: the hosts' owner never owns it. An untyped record, or a group with no other typed
    member, keeps the membership.
    """
    mine = str(category or "").strip().lower()
    others = {str(c or "").strip().lower() for c in other_categories} - {"", UNTYPED_CATEGORY}
    return bool(mine) and mine != UNTYPED_CATEGORY and bool(others) and mine not in others


def _ranked(candidates: Iterable[Candidate]) -> list[Candidate]:
    return sorted(candidates, key=lambda c: (-c.assets, _key(c.name)))


def team_names(candidates: Iterable[Candidate]) -> list[str]:
    """The owner texts that may name a platform group (no email), lower-cased (pure, #2577)."""
    return sorted({k for k in (_key(c.owner) for c in candidates if c.owner and not _email(c.owner)) if k})


def _resolve(
    owner: str, users_by_email: Mapping[str, uuid.UUID], teams: Mapping[str, Team]
) -> tuple[uuid.UUID | None, Team | None]:
    """The person and, for a team owner, the team an owner text names; ``(None, None)`` when neither."""
    user = users_by_email.get(_email(owner))
    if user is not None:
        return user, None
    team = teams.get(_key(owner))
    return (team.lead, team) if team is not None else (None, None)


def pick_route(
    groups: Iterable[Candidate],
    primary_assets: Iterable[Candidate],
    users_by_email: Mapping[str, uuid.UUID],
    *,
    affected: int,
    default: str = "",
    teams: Mapping[str, Team] | None = None,
) -> Route:
    """The owner of a case: the majority asset group's owner, a primary asset's, then the default (pure, #2560).

    Only an owner that is an account or a platform group with an active member
    (*teams*, by lower-cased name, #2577) counts: a group whose owner is neither
    is passed over for the next one. The device user (an asset record's owner)
    is never a candidate. Answers an empty :class:`Route` when none resolves.
    """
    known = teams or {}
    ranked = [(c, *_resolve(c.owner, users_by_email, known)) for c in _ranked(groups)]
    owned = [(c, user, team) for c, user, team in ranked if user is not None]
    if owned:
        chosen, user, team = owned[0]
        of = f" of {affected}" if affected else ""
        contributors: dict[uuid.UUID, str] = {}
        for c, other, _team in owned[1:]:
            if other is not None and other != user and other not in contributors:
                contributors[other] = f"{FROM_GROUP}: {c.name}"
        reason = f"{FROM_GROUP}: {chosen.name} ({chosen.assets}{of} affected assets)"
        return Route(user, reason, tuple(contributors.items()), team)
    for c in _ranked(primary_assets):
        accountable, team = _resolve(c.owner, users_by_email, known)
        if accountable is not None:
            return Route(accountable, f"{FROM_PRIMARY}: {c.name}", team=team)
    fallback, team = _resolve(default, users_by_email, known) if _key(default) else (None, None)
    return Route(fallback, FROM_DEFAULT, team=team) if fallback is not None else Route()


def pick_decider(
    deciders: Iterable[tuple[uuid.UUID, str]], admins: Iterable[tuple[uuid.UUID, str]], seed_email: str = ""
) -> tuple[uuid.UUID | None, str | None]:
    """The CTEM decider a case falls back to (pure, #2452).

    *deciders* and *admins* are ``(user id, email)`` of active accounts, already
    ordered by account creation then id. The decide groups' members first, else
    the administrators; the seed account only when it is the only one. Answers
    ``(user id, reason)``, ``(None, None)`` when nobody decides.
    """
    seed = (seed_email or "").strip().lower()
    for people, source in ((list(deciders), "decide group member"), (list(admins), "administrator")):
        unique = list(dict.fromkeys(people))
        persons = [p for p in unique if (p[1] or "").strip().lower() != seed] or unique
        if persons:
            how = f"{FROM_DECIDER} ({source}"
            how += ")" if len(persons) == 1 else f", first of {len(persons)} by account creation)"
            return persons[0][0], how
    return None, None


def decide_team(groups: Iterable[tuple[uuid.UUID, str]], teams: Mapping[str, Team]) -> Team | None:
    """The team the decider fallback routes to (pure, #4963): the one group granting ``decide`` with notify on.

    *groups* are ``(group id, name)`` of the decide groups with an active member; *teams* the
    :func:`team_owners` of their names. ``None`` when none or several groups decide.
    """
    unique = dict(groups)
    if len(unique) != 1:
        return None
    ((group_id, name),) = unique.items()
    team = teams.get(_key(name))
    return team if team is not None and team.id == group_id else None


async def decider_owner(db: AsyncSession) -> tuple[Any, ...]:
    """The person who decides CTEM, by :func:`pick_decider`, and the decide team (#4963) when one group decides.

    ``(user id, reason, team)``; ``(None, None)`` when the read fails. With one decide group the
    case is that group's: the owner is its lead (first active manager, else first active member).
    """
    from app.core.config import settings
    from app.models.group import Group, GroupMember
    from app.models.user import User

    order = (User.created_at.asc(), User.id.asc())
    try:
        async with db.begin_nested():
            deciders = (
                await db.execute(
                    select(User.id, User.email, Group.id, Group.name)
                    .join(GroupMember, GroupMember.user_id == User.id)
                    .join(Group, Group.id == GroupMember.group_id)
                    .where(Group.ctem_access == "decide", Group.ctem_notify.is_(True), User.is_active.is_(True))
                    .order_by(*order)
                )
            ).all()
            admins = (
                await db.execute(
                    select(User.id, User.email).where(User.role == "admin", User.is_active.is_(True)).order_by(*order)
                )
            ).all()
            groups = [(r[2], str(r[3] or "")) for r in deciders]
            names = sorted({_key(name) for _gid, name in groups if _key(name)})
            team = decide_team(groups, await team_owners(db, names) if len(dict(groups)) == 1 else {})
    except Exception:  # never fails a case opening or a sweep
        logger.info("CTEM decider unavailable", exc_info=True)
        return None, None
    owner, how = pick_decider(
        [(r[0], str(r[1] or "")) for r in deciders],
        [(r[0], str(r[1] or "")) for r in admins],
        str(settings.admin_email or ""),
    )
    if team is not None and owner is not None:
        return team.lead, how, team
    return owner, how, None


async def case_asset_names(db: AsyncSession, signal: Any, case: Any = None) -> list[str]:
    """The affected asset names of a case: the signal's, else the assets running an upgrade case's product.

    #5114: a signal that names its assets is the case's own scope; the organization-wide list of the
    assets running the product (every install of 7-Zip) is read only when the signal names none.
    #5145: the assets its gate decision matched count as named (:func:`case_signal_asset_names`).
    """
    names = case_signal_asset_names(signal) if signal is not None else []
    if case is not None and not names:
        from app.services.ctem_case_versions import running_asset_names

        names += [_key(n) for n in await running_asset_names(db, case)]
    return list(dict.fromkeys(n for n in names if n))[:MAX_ASSETS]


async def route_case(
    db: AsyncSession,
    organization_id: uuid.UUID | None,
    names: Sequence[str],
    primary_names: Sequence[str] = (),
    *,
    profile_owners: Mapping[str, str] | None = None,
    decider: tuple[Any, ...] | None = None,
    default: str | None = None,
) -> Route:
    """The route of a case over its affected asset *names*: groups, primary assets, default, then the decider.

    One savepoint for the inventory reads: a failed read routes on the default
    and the decider only. *decider* is the decider already read by the caller (one read per sweep),
    *default* the default case owner text the caller read (:func:`default_owner`); ``None`` reads the
    environment seed alone.
    """
    route = Route()
    if default is None:
        default = default_owner_email()
    try:
        async with db.begin_nested():
            groups, primaries = await _candidates(db, organization_id, names, primary_names, profile_owners)
            emails = sorted(
                {e for e in (_email(c.owner) for c in [*groups, *primaries]) if e} | ({_email(default)} - {""})
            )
            users = await _users(db, emails)
            fallback = [Candidate("", default, 0)] if default and not _email(default) else []
            teams = await team_owners(db, team_names([*groups, *primaries, *fallback]))
        route = pick_route(groups, primaries, users, affected=len(names), default=default, teams=teams)
    except Exception:  # the inventory never breaks a case opening or a sweep
        logger.info("CTEM case owner routing unavailable", exc_info=True)
    if route.owner is not None:
        return route
    owner, how, *rest = decider if decider is not None else await decider_owner(db)
    team = rest[0] if rest and isinstance(rest[0], Team) else None
    return Route(owner, how, team=team) if owner is not None else Route()


async def route_for_signal(db: AsyncSession, signal: Any, case: Any = None) -> Route:
    """The :class:`Route` of a case opened from *signal* (#2560, its team #2577)."""
    names = await case_asset_names(db, signal, case)
    org = getattr(signal, "organization_id", None)
    default = await default_owner(db, org)
    return await route_case(db, org, names, primary_asset_names(signal), default=default)


async def team_owners(db: AsyncSession, names: Sequence[str]) -> dict[str, Team]:
    """Lower-cased group name -> :class:`Team`, for the platform groups *names* name with an active member (#2577).

    The lead is the group's first active manager, else its first active member,
    by account creation then id. ``{}`` when no name is given (no read).
    """
    from app.models.group import Group, GroupManager, GroupMember
    from app.models.user import User

    if not names:
        return {}
    order = (User.created_at.asc(), User.id.asc())
    found: dict[str, Team] = {}
    for link in (GroupManager, GroupMember):
        rows = await db.execute(
            select(Group.id, Group.name, User.id)
            .join(link, link.group_id == Group.id)
            .join(User, User.id == link.user_id)
            .where(func.lower(Group.name).in_(list(names)), User.is_active.is_(True))
            .order_by(*order)
        )
        for group_id, name, user_id in rows.all():
            found.setdefault(_key(name), Team(group_id, str(name), user_id))
    return found


async def _users(db: AsyncSession, emails: Sequence[str]) -> dict[str, uuid.UUID]:
    from app.models.user import User

    if not emails:
        return {}
    rows = await db.execute(
        select(User.id, func.lower(User.email)).where(
            func.lower(User.email).in_(list(emails)), User.is_active.is_(True)
        )
    )
    return {str(email): user_id for user_id, email in rows.all()}


async def primary_asset_owners(db: AsyncSession, organization_id: uuid.UUID | None) -> dict[str, str]:
    """Primary asset name (lower-cased) -> its owner text, from the organization profile; ``{}`` when none."""
    from app.services.organization_context import current_version

    row = await current_version(db, organization_id)
    profile = getattr(row, "profile", None) or {}
    owners: dict[str, str] = {}
    for item in profile.get("primary_assets") or []:
        if isinstance(item, Mapping) and item.get("name") and item.get("owner"):
            owners[_key(item["name"])[:200]] = str(item["owner"])
    return owners


async def _candidates(
    db: AsyncSession,
    organization_id: uuid.UUID | None,
    names: Sequence[str],
    primary_names: Sequence[str],
    profile_owners: Mapping[str, str] | None,
) -> tuple[list[Candidate], list[Candidate]]:
    """The asset groups and primary assets of the affected *names*, each with its owner and affected count."""
    from app.models.organization_asset_record import (
        OrganizationAssetGroup,
        OrganizationAssetGroupMember,
        OrganizationAssetRecord,
        OrganizationPrimaryAssetLink,
    )

    if organization_id is None:
        return [], []
    record, group, member, link = (
        OrganizationAssetRecord,
        OrganizationAssetGroup,
        OrganizationAssetGroupMember,
        OrganizationPrimaryAssetLink,
    )
    keys = [n[:200] for n in names]
    # name key -> record ids, and record id -> name key (several records may hold one asset).
    record_names: dict[uuid.UUID, str] = {}
    record_categories: dict[uuid.UUID, str] = {}
    if keys:
        for row in (
            await db.execute(
                select(record.id, record.name_key, record.category).where(
                    record.organization_id == organization_id, record.name_key.in_(keys)
                )
            )
        ).all():
            record_names[row[0]] = str(row[1])
            if len(row) > 2 and row[2]:
                record_categories[row[0]] = str(row[2])
    group_assets: dict[uuid.UUID, set[str]] = {}
    group_rows: dict[uuid.UUID, tuple[str, str]] = {}
    group_members: dict[uuid.UUID, set[uuid.UUID]] = {}
    if record_names:
        for group_id, record_id, name, owner in (
            await db.execute(
                select(group.id, member.record_id, group.name, group.fields["owner"].astext)
                .join(member, member.group_id == group.id)
                .where(group.organization_id == organization_id, member.record_id.in_(list(record_names)))
            )
        ).all():
            group_assets.setdefault(group_id, set()).add(record_names[record_id])
            group_rows[group_id] = (str(name or ""), str(owner or ""))
            group_members.setdefault(group_id, set()).add(record_id)
    typed = {
        g
        for g, ids in group_members.items()
        if any(record_categories.get(r, UNTYPED_CATEGORY).lower() != UNTYPED_CATEGORY for r in ids)
    }
    if typed:
        # #5114: what the group's other members are, so a record of another kind never takes its owner.
        others: dict[uuid.UUID, set[str]] = {}
        for group_id, category in (
            await db.execute(
                select(member.group_id, record.category)
                .join(record, record.id == member.record_id)
                .where(member.group_id.in_(list(typed)), member.record_id.not_in(list(record_names)))
                .distinct()
            )
        ).all():
            others.setdefault(group_id, set()).add(str(category or ""))
        for g in typed:
            kept = {
                record_names[r]
                for r in group_members[g]
                if not foreign_member(record_categories.get(r), others.get(g, ()))
            }
            if kept:
                group_assets[g] = kept
            else:
                group_assets.pop(g, None)
    groups = [
        Candidate(name=group_rows[g][0], owner=group_rows[g][1], assets=len(assets))
        for g, assets in group_assets.items()
    ]
    # Primary assets: the links of the affected records and groups, then the signal's scope.
    reached: dict[str, set[str]] = {}
    if record_names or group_assets:
        for key, record_id, group_id in (
            await db.execute(
                select(link.primary_asset_key, link.record_id, link.group_id).where(
                    link.organization_id == organization_id,
                    link.removed.is_(False),
                    (link.record_id.in_(list(record_names)) | link.group_id.in_(list(group_assets))),
                )
            )
        ).all():
            via = {record_names[record_id]} if record_id in record_names else set(group_assets.get(group_id, ()))
            reached.setdefault(_key(key)[:200], set()).update(via)
    for name in primary_names:
        reached.setdefault(name[:200], set())
    primaries: list[Candidate] = []
    if reached:
        owners = profile_owners if profile_owners is not None else await primary_asset_owners(db, organization_id)
        primaries = [Candidate(name=k, owner=owners.get(k, ""), assets=len(v)) for k, v in reached.items()]
    return groups, primaries


def owner_event(case_id: uuid.UUID, route: Route, *, now: Any, actor: str, previous: uuid.UUID | None = None) -> Any:
    """The ``owner`` case event a routing writes: the reason, and the routing version and contributors as evidence."""
    from app.models.ctem_case import CtemCaseEvent

    return CtemCaseEvent(
        case_id=case_id,
        actor=actor,
        kind="owner",
        at=now,
        from_value=str(previous) if previous else None,
        to_value=str(route.owner) if route.owner else None,
        reason=route.reason,
        evidence=route.evidence(),
    )


def _contributor_group(via: object) -> str | None:
    text = str(via or "")
    prefix = f"{FROM_GROUP}: "
    return (text[len(prefix) :] or None) if text.startswith(prefix) else None


def owner_details(events: Iterable[Any], *, system_actor: str = "system") -> dict[str, Any]:
    """The newest ``owner`` event's reason, basis and contributors, for the case read (pure; *events* newest first).

    ``owner_basis`` (#2571) is the data the case detail words in the reader's
    language: ``{"kind": "asset_group", "name", "assets", "affected"}``,
    ``primary_asset`` (name), ``default``, ``decider`` (source, candidates),
    ``kept``, or ``person`` when a person set or cleared the owner; ``None``
    when the reason is none of these. An event written before the basis was
    stored is read from its reason.
    """
    for event in events:
        if getattr(event, "kind", None) != "owner":
            continue
        contributors: list[dict[str, str]] = []
        basis: Any = None
        try:
            value = json.loads(getattr(event, "evidence", None) or "")
        except ValueError:
            value = None
        if isinstance(value, Mapping):
            contributors = [
                {
                    "user_id": str(c.get("user_id")),
                    "via": str(c.get("via") or ""),
                    # The asset group as data (#2571): the UI never shows the stored sentence.
                    "group": _contributor_group(c.get("via")),
                }
                for c in value.get("contributors") or []
                if isinstance(c, Mapping) and c.get("user_id")
            ]
            basis = value.get("basis") if isinstance(value.get("basis"), Mapping) else None
        reason = getattr(event, "reason", None)
        if basis is None:
            basis = basis_of(reason)
        if basis is None and getattr(event, "actor", system_actor) != system_actor:
            basis = {"kind": "person"}
        return {"owner_reason": reason, "owner_basis": basis, "owner_contributors": contributors}
    return {"owner_reason": None, "owner_basis": None, "owner_contributors": []}


#: The routing steps the CTEM settings list (#4963), in order, then a person's choice and the rest.
ROUTING_BASES = ("asset_group", "primary_asset", "default", "decider", "person", "other")


def count_bases(events: Iterable[Any], open_cases: int, *, system_actor: str = "system") -> dict[str, int]:
    """How many open cases each routing basis owns (pure, #4963), from the newest ``owner`` event of each.

    A case with no owner event, or one whose basis is ``kept`` or unknown, counts as ``other``, so the
    counts always add up to *open_cases*.
    """
    counts = dict.fromkeys(ROUTING_BASES, 0)
    seen = 0
    for event in events:
        basis = owner_details([event], system_actor=system_actor)["owner_basis"]
        kind = basis.get("kind") if isinstance(basis, Mapping) else None
        counts[kind if kind in counts else "other"] += 1
        seen += 1
    counts["other"] += max(open_cases - seen, 0)
    return counts


async def routing_overview(db: AsyncSession, organization_id: uuid.UUID | None) -> dict[str, Any]:
    """The case routing the CTEM settings show (#4963): the default owner and the open cases per basis.

    ``{default_owner, seed, decide_groups, open, counts}``: *default_owner* the stored setting (``""``
    when never set), *seed* the ``CTEM_CASE_DEFAULT_OWNER`` value used in its place, *decide_groups*
    the names of the groups granting ``decide`` with notify on, *counts* :func:`count_bases`.
    """
    from app.models.ctem_case import OPEN_STATES, CtemCase, CtemCaseEvent
    from app.models.group import Group
    from app.services.organization_context import current_version

    event = CtemCaseEvent
    scope = (CtemCase.organization_id == organization_id, CtemCase.state.in_(OPEN_STATES), CtemCase.demo.is_(False))
    open_cases = int((await db.execute(select(func.count()).select_from(CtemCase).where(*scope))).scalar() or 0)
    newest = (
        select(event.case_id, event.kind, event.actor, event.reason, event.evidence)
        .join(CtemCase, CtemCase.id == event.case_id)
        .where(*scope, event.kind == "owner")
        .order_by(event.case_id, event.at.desc())
        .distinct(event.case_id)
    )
    events = (await db.execute(newest)).all()
    groups = (
        await db.execute(
            select(Group.name)
            .where(Group.ctem_access == "decide", Group.ctem_notify.is_(True))
            .order_by(func.lower(Group.name))
        )
    ).scalars()
    row = await current_version(db, organization_id)
    profile = getattr(row, "profile", None) or {}
    stored = str(profile.get("case_default_owner") or "").strip() if isinstance(profile, Mapping) else ""
    return {
        "default_owner": stored,
        "seed": default_owner_email(),
        "decide_groups": [str(name) for name in groups if name],
        "open": open_cases,
        "counts": count_bases(events, open_cases),
    }


def routed_mark(route: Route, fingerprint: str) -> str:
    """The routing mark a case keeps after *route* (pure): :data:`ROUTED`, or with the owner texts' *fingerprint*.

    A case routed to an asset group or primary asset owner is settled for this
    routing version; one routed to a fallback (or kept) carries the fingerprint
    of its organization's owner texts, so only a change of those texts routes it
    again.
    """
    return ROUTED if not route.fallback else f"{ROUTED}:{fingerprint}"


def fingerprint_of(
    group_owners: Iterable[tuple[object, object]], profile_owners: Mapping[str, str], default: str | None = None
) -> str:
    """A short digest of the owner texts an organization types (pure): asset group owners, primary asset owners.

    The default case owner counts too (*default*, the environment seed when ``None``), so a
    change of the setting routes the open fallback cases again (#4963). The order of the rows
    and their spacing or case never matter: a sync that rewrites the same owners keeps it.
    """
    groups = sorted({(_key(name), _key(owner)) for name, owner in group_owners if _key(owner)})
    primaries = sorted((_key(name), _key(owner)) for name, owner in profile_owners.items() if _key(owner))
    fallback = _key(default) if default is not None else default_owner_email()
    text = json.dumps([groups, primaries, fallback], separators=(",", ":"))
    return hashlib.sha256(text.encode()).hexdigest()[:16]


async def owner_fingerprint(db: AsyncSession, organization_id: uuid.UUID | None) -> str | None:
    """The :func:`fingerprint_of` of *organization_id*'s owner texts, ``None`` when they cannot be read."""
    from app.models.organization_asset_record import OrganizationAssetGroup

    group = OrganizationAssetGroup
    try:
        async with db.begin_nested():
            rows = (
                await db.execute(
                    select(group.name, group.fields["owner"].astext).where(
                        group.organization_id == organization_id, group.fields["owner"].astext.is_not(None)
                    )
                )
            ).all()
            profile = await primary_asset_owners(db, organization_id)
    except Exception:
        logger.info("CTEM owner texts unavailable", exc_info=True)
        return None
    default = await default_owner(db, organization_id)
    return fingerprint_of(((name, owner) for name, owner in rows), profile, default)


async def route_open_cases(db: AsyncSession, *, now: Any, actor: str = "system", limit: int = ROUTE_BATCH) -> int:
    """Route each open case the system owns (or nobody owns) whose routing mark is stale; how many events written.

    The caller commits. A case where a person ever set or cleared the owner (an
    ``owner`` event by another actor than *actor*) is left as it is. Every case
    routed gets its routing mark (:func:`routed_mark`), which keeps it out of
    the next pass; an ``owner`` event is written only when the owner or the
    owning team changes, or when the same owner is found on another basis than
    the case's newest system ``owner`` event names (#5125: a case re-routed on
    its own assets never keeps the basis of the assets it was opened on), never
    for a routing that lands on the same owner for the same reason. A
    case routed to a fallback is routed again once its organization's owner
    texts changed (:func:`owner_fingerprint`), so the owners filled later reach
    the open cases, and a sync that rewrote the same owners routes nothing. No
    platform event, no notification, no agent run: at most *limit* cases.
    """
    from sqlalchemy import and_, exists, or_

    from app.models.ctem_case import OPEN_STATES, CtemCase, CtemCaseEvent
    from app.models.ctem_signal import CtemSignal

    event = CtemCaseEvent
    by_person = exists().where(event.case_id == CtemCase.id, event.kind == "owner", event.actor != actor)
    open_cases = (CtemCase.state.in_(OPEN_STATES), CtemCase.demo.is_(False), ~by_person)
    marks = await _fallback_marks(db, open_cases)
    # A case routed before the mark existed (an owner event of this version to a group or primary asset owner).
    legacy = and_(
        CtemCase.owner_routed.is_(None),
        exists().where(
            event.case_id == CtemCase.id,
            event.kind == "owner",
            event.evidence.like(f'%"route": {ROUTE_VERSION}%'),
            event.evidence.like('%"fallback": false%'),
        ),
    )
    # An organization whose owner texts cannot be read keeps its fallback cases as they are.
    unread = CtemCase.organization_id.not_in(list(marks)) if marks else CtemCase.organization_id.is_not(None)
    # Never NULL: a NULL comparison would make the negation NULL and hide a case never routed.
    mark_of = func.coalesce(CtemCase.owner_routed, "")
    settled = or_(
        mark_of == ROUTED,
        legacy,
        and_(mark_of.like(f"{ROUTED}:%"), unread),
        *(and_(CtemCase.organization_id == org, mark_of == mark) for org, mark in marks.items()),
    )
    cases = (
        (
            await db.execute(
                select(CtemCase).where(*open_cases, ~settled).order_by(CtemCase.created_at.asc()).limit(limit)
            )
        )
        .scalars()
        .all()
    )
    if not cases:
        return 0
    owners_by_org: dict[Any, dict[str, str]] = {}
    defaults_by_org: dict[Any, str] = {}
    decider = await decider_owner(db)
    count = 0
    for case in cases:
        signals = (
            (await db.execute(select(CtemSignal).where(CtemSignal.case_id == case.id).limit(ROUTE_SIGNALS)))
            .scalars()
            .all()
        )
        names: list[str] = []
        primaries: list[str] = []
        for signal in signals:
            # #5145: the assets the case page shows, the gate decision's matched hosts included.
            names += case_signal_asset_names(signal)
            primaries += primary_asset_names(signal)
        if not names:  # #5114: the signals' own assets first, the product's installs only without them
            names += await case_asset_names(db, None, case)
        names = list(dict.fromkeys(names))[:MAX_ASSETS]
        org = case.organization_id
        if org not in owners_by_org:
            try:
                async with db.begin_nested():
                    owners_by_org[org] = await primary_asset_owners(db, org)
            except Exception:
                logger.info("CTEM primary asset owners unavailable", exc_info=True)
                owners_by_org[org] = {}
            defaults_by_org[org] = await default_owner(db, org)
        route = await route_case(
            db,
            org,
            names,
            list(dict.fromkeys(primaries)),
            profile_owners=owners_by_org[org],
            decider=decider,
            default=defaults_by_org[org],
        )
        if route.owner is None:  # nobody to route to: the current owner stays (none included).
            route = Route(case.owner_user_id, FROM_KEPT)
        mark = marks.get(org)
        case.owner_routed = routed_mark(route, mark.split(":", 1)[1]) if mark else routed_mark(route, "unread")
        team = getattr(case, "owner_group_id", None) if route.reason == FROM_KEPT else route.team_id
        same = route.owner == case.owner_user_id and team == getattr(case, "owner_group_id", None)
        if same and (route.reason == FROM_KEPT or not await _basis_changed(db, case.id, route.reason, actor)):
            continue  # the same owner, team and reason: nothing changed, nothing recorded.
        db.add(owner_event(case.id, route, now=now, actor=actor, previous=case.owner_user_id))
        case.owner_user_id = route.owner
        case.owner_group_id = team
        count += 1
    return count


async def _basis_changed(db: AsyncSession, case_id: Any, reason: str | None, actor: str) -> bool:
    """Whether the newest ``owner`` event *actor* wrote on the case names another reason than *reason* (#5125).

    ``False`` when the case has no such event: a case the system never explained gets no event here.
    """
    from app.models.ctem_case import CtemCaseEvent

    event = CtemCaseEvent
    rows = (
        (
            await db.execute(
                select(event.reason)
                .where(event.case_id == case_id, event.kind == "owner", event.actor == actor)
                .order_by(event.at.desc())
                .limit(1)
            )
        )
        .scalars()
        .all()
    )
    return bool(rows) and rows[0] is not None and rows[0] != reason


async def _fallback_marks(db: AsyncSession, open_cases: Sequence[Any]) -> dict[Any, str]:
    """Organization id -> the routing mark its fallback cases carry when settled, for the organizations of the
    open cases *open_cases* selects; an organization whose owner texts cannot be read is left out."""
    from app.models.ctem_case import CtemCase

    orgs = (await db.execute(select(CtemCase.organization_id).where(*open_cases).distinct())).scalars().all()
    marks: dict[Any, str] = {}
    for org in orgs:
        fingerprint = await owner_fingerprint(db, org)
        if fingerprint is not None:
            marks[org] = f"{ROUTED}:{fingerprint}"
    return marks


async def backfill_owners(db: AsyncSession, *, now: Any, actor: str = "system") -> int:
    """The case sweep's owner pass (#2452, #2560): :func:`route_open_cases`. The caller commits."""
    return await route_open_cases(db, now=now, actor=actor)
