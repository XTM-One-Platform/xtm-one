# SPDX-License-Identifier: Apache-2.0

"""The owner a CTEM case is routed to (#1736 slice 3, #2452, #2560, #5148).

The case owner does the fix. Since #5148 (slice 2 of #5147) it is read from the
owner references of the inventory (``services/inventory/asset_owners.py``,
#5150): an owner is an XTM One user or a platform group (a team), never text.
Primary assets are business context only and never give an owner; the device
user an endpoint source reports is shown, never an owner.

The owner comes, in order (Sam, 12 Dec 2026):

1. the majority owner: each affected asset resolves to its effective owner (the
   owner set on the asset, else the owner of the smallest owned asset group it
   belongs to, else the instance default); the owner holding the most of the
   case's assets takes the case, the others are its contributors. A tie goes to
   the owner of the most critical asset; a tie left after that goes to step 2.
   A record of a kind the group's other members are not (a web application in a
   dynamic endpoints group) never takes that group's owner (#5114,
   :func:`foreign_member`);
2. the instance default case owner (#4963): the ``case_default_owner`` of the
   organization profile, set in the CTEM settings, else the
   ``CTEM_CASE_DEFAULT_OWNER`` environment variable that seeds it; an email or
   a platform group name;
3. the person who decides CTEM (#2452): the active members of the groups
   granting ``decide`` with notify on, else the active administrators; the
   seed account (``ADMIN_EMAIL``) only when it is the sole candidate. Of
   several, the first by account creation, then id. When exactly one group
   grants ``decide`` with notify on, the case is that group's, as a team (#4963);
4. else none (an instance with no active administrator).

A case has ONE owner (#5271): a team (``ctem_cases.owner_group_id``, #2577,
``owner_user_id`` NULL) or a person (``owner_user_id``, ``owner_group_id``
NULL), never both (``ck_ctem_cases_one_owner``). No team lead is stored: the
team's active managers and members act for it. A group with no active manager
or member, or a deactivated user, never owns a case. The reason (``asset group: All MacOS x86_64 (12 of 15
devices of the case)``, ``asset owner (3 of 4 devices of the case)``, ``fallback: CTEM
decider (administrator)``) is the ``reason`` of the ``owner`` case event, the
contributors and the routing version its ``evidence`` (JSON), so a wrong
routing is diagnosable from the case.

The owner is set at the opening by this code, never by the loop agent. The case
sweep re-routes the open cases whose owner the system set before this routing
(:func:`route_open_cases`): batched and capped, no platform event and no
notification, so no agent run per case. The routing version bump of #5148 routes
every open system-routed case once more. An ``owner`` event is written only when
the owner, the owning team or the routing reason (its basis) changes;
``ctem_cases.owner_routed`` (the routing mark, :func:`routed_mark`) keeps a
routed case out of the next pass, and a case routed to a fallback is routed
again only when its organization's owners changed (:func:`owner_fingerprint`).
A case a person gave an owner to, or cleared, is never touched again.

:func:`pick_case_owner`, :func:`route_of` and :func:`pick_decider` are pure
(testable); the reads go through one savepoint and never fail a case opening or
a sweep.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import time
import uuid
from collections import Counter
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.inventory.asset_owners import FROM_ASSET as ASSET_FROM_ASSET
from app.services.inventory.asset_owners import FROM_DEFAULT as ASSET_FROM_DEFAULT
from app.services.inventory.asset_owners import FROM_GROUP as ASSET_FROM_GROUP
from app.services.inventory.asset_owners import EffectiveOwner, OwnerReads, OwnerRef

logger = logging.getLogger(__name__)

#: The scope sources of a decision that name an asset of the inventory.
ASSET_SOURCES: tuple[str, ...] = ("asset", "asset_group")
#: Most asset names one signal, or a product's installs, give a case.
MAX_ASSETS = 1000
#: How the owner was found, the head of the reason of the ``owner`` case event.
FROM_GROUP = "asset group"
FROM_ASSET = "asset owner"
#: An owner event written before #5148 (routing version 6 and earlier): read, never written again.
FROM_PRIMARY = "primary asset"
FROM_DEFAULT = "fallback: instance default owner"
FROM_DECIDER = "fallback: CTEM decider"
FROM_KEPT = "fallback: kept, no owner found"
#: The routing version the ``owner`` event's evidence and the case's routing mark carry.
# 3: a platform group owner text routes to that team (#2577); 4: a group of other kinds of asset never owns one (#5114);
# 5: a re-route to the same owner whose basis changed records it, so the case explains its own assets (#5125);
# 6: the assets the gate decision matched are the case's own, never the product's installs (#5145);
# 7: the owner is the majority effective owner of the case's assets, users and groups by reference, primary assets
#    never count (#5148)
# 8: the ratio counts distinct affected hosts on both sides, a host under two names or on two unreconciled
#    inventory assets once (#5924)
# 9: names are one host only on a certain match, an ambiguous name never joins two devices and counts for an owner
#    only when its candidates share that owner; every signal of the case is read (#6596)
# 10: an OpenAEV reference is the host it stands for, never a second host of the ratio (#6699)
# 11: the inventory asset of the device id a signal carries is its host, whatever its name matches (#6688)
ROUTE_VERSION = 11
#: An asset criticality, ranked: the tie between owners holding as many assets goes to the most critical one.
CRITICALITY_RANK: dict[str, int] = {"critical": 4, "high": 3, "medium": 2, "low": 1}
#: The routing mark of a case routed to an asset or asset group owner: never routed again by this version.
ROUTED = f"v{ROUTE_VERSION}"
#: The record category that says nothing of what an asset is: it never excludes a group (#5114).
UNTYPED_CATEGORY = "generic_asset"
#: Most open cases one sweep re-routes (#2560); the rest wait for the next sweep.
ROUTE_BATCH = 100
#: What the ``unreconciled`` names of an owner basis are (#6596), for whoever reads the case.
UNRECONCILED_NOTE = (
    "names matching several inventory records, not a list of extra devices: each counts as one device unless the "
    "case names one of its records on its own, so two spellings of one device count as two, and several devices that "
    "share one such name count as one, until its records are reconciled in the inventory"
)


def _key(value: object) -> str:
    return " ".join(str(value or "").split()).casefold()


@dataclass(frozen=True)
class Team:
    """A platform group with an active manager or member (#2577): it can own a case as a team."""

    id: uuid.UUID
    name: str


#: A contributor of a route: ``("user" | "group", id, via)``, a person or a team owning some of the case's assets.
Contributor = tuple[str, uuid.UUID, str]


def owner_value(user_id: object, group_id: object) -> str | None:
    """The ``from_value`` / ``to_value`` of an ``owner`` case event (pure, #5271).

    A person owner is their user id, a team owner ``group:<id>``, nobody ``None``.
    """
    if group_id:
        return f"group:{group_id}"
    return str(user_id) if user_id else None


@dataclass(frozen=True)
class Route:
    """Where a case goes: a person (*owner*) or a team (*team*), never both; why, and the contributors."""

    owner: uuid.UUID | None = None
    reason: str | None = None
    contributors: tuple[Contributor, ...] = field(default_factory=tuple)
    team: Team | None = None
    #: The affected names that match several canonical inventory assets (#5924), never joined on a guess (#6596).
    unreconciled: tuple[str, ...] = field(default_factory=tuple)

    def __post_init__(self) -> None:
        if self.owner is not None and self.team is not None:
            raise ValueError("a case route names a person or a team, never both (#5271)")

    def evidence(self) -> str:
        """The ``evidence`` of the ``owner`` case event: the routing version, the basis and the contributors (JSON)."""
        basis = basis_of(self.reason)
        if basis is not None and self.team is not None:
            basis = {**basis, "team": {"id": str(self.team.id), "name": self.team.name}}
        if basis is not None and self.unreconciled and basis.get("kind") in ("asset", "asset_group"):
            basis = {**basis, "unreconciled": list(self.unreconciled), "unreconciled_note": UNRECONCILED_NOTE}
        return json.dumps(
            {
                "route": ROUTE_VERSION,
                "fallback": self.fallback,
                "basis": basis,
                "contributors": [{f"{kind}_id": str(ref), "via": via} for kind, ref, via in self.contributors],
            },
            sort_keys=True,
        )

    @property
    def empty(self) -> bool:
        """Whether the route names nobody (no person and no team)."""
        return self.owner is None and self.team is None

    @property
    def team_id(self) -> uuid.UUID | None:
        """The owning team's group id, ``None`` when a person owns the case."""
        return self.team.id if self.team is not None else None

    @property
    def fallback(self) -> bool:
        """Whether no asset or asset group owner was found (a default, the decider, or kept)."""
        return not (self.reason or "").startswith((FROM_GROUP, FROM_ASSET, FROM_PRIMARY))


#: What an owner reason counts: every device of the case, the fixed ones included. Before #6724 it called them all
#: "affected assets", a wording the events written then still hold.
_OLD_WORDING = " affected assets)"
_WORDING = " devices of the case)"
_COUNTED = "(?:devices of the case|affected assets)"


def worded(reason: str | None) -> str | None:
    """An owner *reason* as it is worded today (pure, #6724): the count of an older one is about the same devices."""
    if not reason or basis_of(reason) is None:
        return reason
    text = reason.strip()
    return text.removesuffix(_OLD_WORDING) + _WORDING if text.endswith(_OLD_WORDING) else reason


def basis_of(reason: str | None) -> dict[str, Any] | None:
    """The basis of an owner *reason* this module wrote (pure, #2571); ``None`` for any other text.

    Reads an ``owner`` event written before the basis was stored, so every routed
    case explains its owner, never only the new ones.
    """
    text = (reason or "").strip()
    if not text:
        return None
    group = re.fullmatch(rf"{re.escape(FROM_GROUP)}: (.+) \((\d+)(?: of (\d+))? {_COUNTED}\)", text, re.S)
    if group:
        return {
            "kind": "asset_group",
            "name": group.group(1),
            "assets": int(group.group(2)),
            "affected": int(group.group(3)) if group.group(3) else None,
        }
    asset = re.fullmatch(rf"{re.escape(FROM_ASSET)} \((\d+)(?: of (\d+))? {_COUNTED}\)", text)
    if asset:
        return {
            "kind": "asset",
            "assets": int(asset.group(1)),
            "affected": int(asset.group(2)) if asset.group(2) else None,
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
    from app.services.domain_settings import stored_profile
    from app.services.organization.profile import current_version

    try:
        async with db.begin_nested():
            row = await current_version(db, organization_id)
    except Exception:
        logger.info("CTEM default case owner unavailable", exc_info=True)
        return default_owner_email()
    profile = await stored_profile(db, row)
    return default_owner_of(profile.get("case_default_owner") if isinstance(profile, Mapping) else None)


def _every_asset_name(signal: Any) -> list[str]:
    """:func:`asset_names` before its bound (pure)."""
    from app.services.ctem_object_references import object_reference, subject_assets
    from app.services.ctem_primary_assets import decision_assets

    kind, ref = getattr(signal, "subject_kind", None), getattr(signal, "subject_ref", None)
    decision = getattr(signal, "decision", None)
    names = list(subject_assets(kind, ref, decision, getattr(signal, "evidence", None)))
    if kind == "asset" and object_reference(ref):
        names.extend(decision_assets(decision))
    names.extend(n for n in _scope_names(signal, ASSET_SOURCES) if not object_reference(n))
    return list(dict.fromkeys(k for k in map(_key, names) if k))


def asset_names(signal: Any) -> list[str]:
    """The asset names a signal names: its subject when it is an asset, then its scope's asset sources (pure).

    A subject that is an OpenAEV reference is the host it stands for (#6699): the assets the gate decision
    matched, else the one its evidence names.
    """
    return _every_asset_name(signal)[:MAX_ASSETS]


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


def case_signal_assets_cut(signal: Any) -> bool:
    """Whether a signal reaches more assets than :func:`case_signal_asset_names` lists (pure, #6705).

    Past :data:`MAX_ASSETS`, or when its gate decision kept only the first of its proven links
    (:func:`~app.services.ctem_primary_assets.decision_assets_cut`): such a list never proves a case fixed.
    """
    from app.services.ctem_primary_assets import decision_assets, decision_assets_cut

    decision = getattr(signal, "decision", None)
    if decision_assets_cut(decision):
        return True
    matched = {_key(n) for n in decision_assets(decision)}
    return len({*_every_asset_name(signal), *matched}) > MAX_ASSETS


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


def criticality_rank(value: object) -> int:
    """The rank of an asset criticality (pure): critical 4, high 3, medium 2, low 1, anything else 0."""
    return CRITICALITY_RANK.get(str(value or "").strip().lower(), 0)


@dataclass(frozen=True)
class Holding:
    """An owner of some of a case's assets: the owner, how many it holds, and where its ownership comes from.

    *origin* is the most common origin of its assets (``asset``, ``asset_group``, ``default``), *via* the
    asset group most of its inherited assets come from (``""`` for another origin).
    """

    owner: OwnerRef
    assets: int
    origin: str
    via: str = ""


@dataclass(frozen=True)
class Host:
    """One device a case affects (#6596): the names it is given, the first one first.

    *asset* is the one inventory asset its names are certain of, ``None`` for an ambiguous or an unknown
    name; *candidates* are every asset its names match.
    """

    names: tuple[str, ...]
    asset: Any = None
    candidates: tuple[Any, ...] = ()


@dataclass(frozen=True)
class AffectedHosts:
    """The distinct hosts a case affects (#5924): the unit of its title and of both sides of the owner ratio.

    *unreconciled* are the names that match several canonical assets.
    """

    hosts: tuple[Host, ...] = ()
    unreconciled: tuple[str, ...] = field(default_factory=tuple)

    @property
    def count(self) -> int:
        """How many distinct hosts the affected names name."""
        return len(self.hosts)


def affected_hosts(
    names: Sequence[str], assets_of_name: Mapping[str, Iterable[Any]], unknown: Collection[str] = ()
) -> AffectedHosts:
    """The distinct hosts of the affected *names* (pure, #5924, #6596).

    *assets_of_name* maps a name to the canonical inventory assets it matches. Names are one host only on
    a certain match: they match the same single asset (``host-a`` and ``host-a.corp.example``), or an
    ambiguous name has exactly one candidate the case names on its own
    (:func:`~app.services.ctem_case_assets.settle_ambiguous`, the rule of the case page's fold). Any other
    ambiguous name is a host of its own: it never joins two assets, nor another ambiguous name. *unknown* are
    the names of a device whose id the inventory does not hold: an ambiguous one stays a host of its own (#6688).
    """
    from app.services.ctem_case_assets import settle_ambiguous

    ordered = list(dict.fromkeys(n for n in names if n))
    found = {n: tuple(dict.fromkeys(assets_of_name.get(n, ()))) for n in ordered}
    certain = {n: (a[0], "") for n, a in found.items() if len(a) == 1}
    several = {n: [(asset, "") for asset in a] for n, a in found.items() if len(a) > 1}
    open_to = {n: hits for n, hits in several.items() if n not in unknown}
    certain.update(settle_ambiguous(ordered, certain, open_to))
    members: dict[tuple[str, Any], list[str]] = {}
    for name in ordered:
        key = ("asset", certain[name][0]) if name in certain else ("name", _key(name))
        members.setdefault(key, []).append(name)
    hosts = tuple(
        Host(
            tuple(group),
            value if kind == "asset" else None,
            tuple(dict.fromkeys(a for n in group for a in found[n])),
        )
        for (kind, value), group in members.items()
    )
    return AffectedHosts(hosts, tuple(several))


@dataclass(frozen=True)
class CaseOwner:
    """The owner a case goes to (:func:`pick_case_owner`) and the other owners of its assets (contributors)."""

    owner: Holding
    contributors: tuple[Holding, ...] = field(default_factory=tuple)


#: Of several origins of one owner's assets, the one named first wins a tie.
_ORIGIN_ORDER = (ASSET_FROM_GROUP, ASSET_FROM_ASSET, ASSET_FROM_DEFAULT)


#: One host of a case for the owner count (#6596): the asset its names are certain of, and every asset they match.
HostAssets = tuple[Any, tuple[Any, ...]]


def _owned(owners: Mapping[Any, EffectiveOwner], host: HostAssets) -> tuple[OwnerRef, list[Any]] | None:
    """The one owner of *host* and its assets that owner holds (pure, #6596); ``None`` when nobody is certain.

    The owner of the asset the host is certain of; else the owner all its owned candidates share. A host whose
    candidates have several owners counts for none of them: it stays in the denominator alone.
    """
    certain, candidates = host
    for assets in ((certain,), candidates):
        owned = [(a, owners[a].owner) for a in assets if a in owners]
        refs = {ref for _a, ref in owned if ref is not None}
        if refs:
            only = next(iter(refs))
            return (only, [a for a, ref in owned if ref is not None]) if len(refs) == 1 else None
    return None


def _holding(owner: OwnerRef, assets: Sequence[Any], owners: Mapping[Any, EffectiveOwner], held: int) -> Holding:
    origins = [owners[a].origin or ASSET_FROM_DEFAULT for a in assets]
    origin = min(set(origins), key=lambda o: (-origins.count(o), _ORIGIN_ORDER.index(o) if o in _ORIGIN_ORDER else 9))
    via = ""
    if origin == ASSET_FROM_GROUP:
        names = [g.name for a in assets if (g := owners[a].via_group) is not None]
        via = min(set(names), key=lambda n: (-names.count(n), _key(n))) if names else ""
    return Holding(owner, held, origin, via)


def pick_case_owner(
    owners: Mapping[Any, EffectiveOwner], rank: Mapping[Any, int], hosts: Iterable[HostAssets] | None = None
) -> CaseOwner | None:
    """The owner of a case over the effective owners of its assets (pure, #5148; Sam, 12 Dec 2026).

    *owners* maps each affected asset to its :class:`EffectiveOwner` (asset > smallest owned asset
    group > instance default, primary assets never count), *rank* each asset to its
    :func:`criticality_rank`. The owner holding the most hosts wins; a tie goes to the owner of
    the most critical asset; a tie left after that answers ``None``, so the case falls to the
    instance default owner. The other owners are the contributors, most hosts first.
    *hosts* (:func:`host_assets`, #5924, #6596) are the case's hosts, each counted once and for one
    owner at most (:func:`_owned`); without them each asset is a host.
    """
    count: dict[OwnerRef, int] = {}
    held: dict[OwnerRef, dict[Any, None]] = {}
    for host in [(a, (a,)) for a in owners] if hosts is None else hosts:
        if (found := _owned(owners, host)) is not None:
            owner, assets = found
            count[owner] = count.get(owner, 0) + 1
            held.setdefault(owner, {}).update(dict.fromkeys(assets))
    if not held:
        return None
    top = max(count.values())
    tied = [o for o in held if count[o] == top]
    if len(tied) > 1:
        best = {o: max((rank.get(a, 0) for a in held[o]), default=0) for o in tied}
        highest = max(best.values())
        tied = [o for o in tied if best[o] == highest]
    if len(tied) != 1:
        return None
    winner = tied[0]
    others = sorted((o for o in held if o != winner), key=lambda o: (-count[o], o.kind, str(o.group_id or o.user_id)))
    return CaseOwner(
        _holding(winner, list(held[winner]), owners, count[winner]),
        tuple(_holding(o, list(held[o]), owners, count[o]) for o in others),
    )


def _reason(holding: Holding, affected: int) -> str:
    # #5924: the numerator is a part of the denominator, never above it.
    assets = min(holding.assets, affected) if affected else holding.assets
    of = f" of {affected}" if affected else ""
    if holding.origin == ASSET_FROM_GROUP and holding.via:
        return f"{FROM_GROUP}: {holding.via} ({assets}{of}{_WORDING}"
    if holding.origin == ASSET_FROM_ASSET:
        return f"{FROM_ASSET} ({assets}{of}{_WORDING}"
    return FROM_DEFAULT


def _ref(owner: OwnerRef, teams: Mapping[uuid.UUID, Team]) -> tuple[str, uuid.UUID] | None:
    """``("user", id)`` or ``("group", id)`` of an owner; ``None`` for a group with no active member."""
    if owner.group_id is not None:
        return ("group", owner.group_id) if owner.group_id in teams else None
    return ("user", owner.user_id) if owner.user_id is not None else None


def route_of(
    choice: CaseOwner | None,
    teams: Mapping[uuid.UUID, Team],
    *,
    affected: int,
    unreconciled: Sequence[str] = (),
) -> Route:
    """The :class:`Route` of a :func:`pick_case_owner` choice (pure); an empty one when nobody can take it.

    A group owner gives a team-only route (*teams*, by group id, holds the groups with an active
    manager or member); a group with no active member takes nothing, so the case falls back. A
    person owner gives a person-only route. The contributors follow the same rule (#5271).
    *affected* is the count of distinct hosts and *unreconciled* the names on several canonical
    assets, named in the basis (#5924).
    """
    if choice is None:
        return Route()
    winner = _ref(choice.owner.owner, teams)
    if winner is None:
        return Route()
    contributors: dict[tuple[str, uuid.UUID], str] = {}
    for other in choice.contributors:
        ref = _ref(other.owner, teams)
        if ref is not None and ref != winner and ref not in contributors:
            via = f"{FROM_GROUP}: {other.via}" if other.origin == ASSET_FROM_GROUP and other.via else FROM_ASSET
            contributors[ref] = via
    found = tuple((kind, ref, via) for (kind, ref), via in contributors.items())
    reason = _reason(choice.owner, affected)
    flagged = tuple(unreconciled)
    if winner[0] == "group":
        return Route(None, reason, found, teams[winner[1]], unreconciled=flagged)
    return Route(winner[1], reason, found, unreconciled=flagged)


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
    case is that group's, as a team: ``(None, reason, team)`` (#5271, no lead).
    """
    from app.core.config import settings
    from app.models.group import Group, GroupMember
    from app.models.user import User
    from app.services.ctem_access import decide_groups_query

    order = (User.created_at.asc(), User.id.asc())
    deciding = decide_groups_query().with_only_columns(Group.id).order_by(None)
    try:
        async with db.begin_nested():
            deciders = (
                await db.execute(
                    select(User.id, User.email, Group.id, Group.name)
                    .join(GroupMember, GroupMember.user_id == User.id)
                    .join(Group, Group.id == GroupMember.group_id)
                    .where(Group.id.in_(deciding), User.is_active.is_(True))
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
        return None, how, team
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
    *,
    decider: tuple[Any, ...] | None = None,
    default: str | None = None,
    reads: OwnerReads | None = None,
    pinned: Mapping[str, str] | None = None,
    unknown: Collection[str] = (),
) -> Route:
    """The route of a case over its affected asset *names* (#5148): the majority owner, the default, the decider.

    Each affected asset resolves to its effective owner (``organization_asset_owners.effective_owners``:
    the asset's own, else the smallest owned asset group's, else the instance default); the owner
    holding the most of them takes the case (:func:`pick_case_owner`). Primary assets never give an
    owner. One savepoint for the inventory reads: a failed read routes on the default and the decider
    only. *decider* is the decider already read by the caller (one read per sweep), *default* the
    default case owner text the caller read (:func:`default_owner`); ``None`` reads the environment
    seed alone. *reads* are the organization's reads the cases of one pass share (#6596). *pinned* are the
    names a device id decided, each with its one inventory asset, *unknown* those of a device the inventory
    does not hold (``ctem_case_signal_devices.SignalNames.routing``, #6688).
    """
    from app.services.inventory.asset_owners import effective_owners

    route = Route()
    if default is None:
        default = default_owner_email()
    try:
        async with db.begin_nested():
            if organization_id is not None and names:
                # One name is one host: nothing to join, no identifier lookup.
                known = {n: (pinned[n],) for n in names if pinned and n in pinned}
                asked = [n for n in names if n not in known]
                found = await host_candidates(db, organization_id, asked) if asked and len(set(names)) > 1 else {}
                found = {**found, **known}
                also = [uuid.UUID(a) for a in dict.fromkeys(a for ids in found.values() for a in ids)]
                shared: dict[str, Any] = {} if reads is None else {"reads": reads}
                extra: dict[str, Any] = {**shared, "also": also} if also else shared
                # #6688: a name a device id decided is never looked up: another asset may carry it.
                assets, rank, exclude, by_name = await _case_assets(db, organization_id, asked, **extra)
                owners = (
                    await effective_owners(db, organization_id, assets, exclude=exclude, **shared) if assets else {}
                )
                matches = {n: found.get(n) or sorted(str(a) for a in by_name.get(n, ())) for n in names}
                hosts = affected_hosts(names, matches, unknown)
                choice = pick_case_owner(owners, rank, host_assets(hosts, by_name, assets))
                groups = {h.owner.group_id for h in ((choice.owner, *choice.contributors) if choice else ())}
                teams = await teams_by_id(db, [g for g in groups if g is not None])
                route = route_of(choice, teams, affected=hosts.count, unreconciled=hosts.unreconciled)
            if route.empty and _key(default):
                route = await _default_route(db, default)
    except Exception:  # the inventory never breaks a case opening or a sweep
        logger.info("CTEM case owner routing unavailable", exc_info=True)
    if not route.empty:
        return route
    owner, how, *rest = decider if decider is not None else await decider_owner(db)
    team = rest[0] if rest and isinstance(rest[0], Team) else None
    if team is not None:
        return Route(None, how, team=team)
    return Route(owner, how) if owner is not None else Route()


async def _default_route(db: AsyncSession, default: str) -> Route:
    """The instance default owner text as a route: an active account, or a platform group with an active member."""
    from app.services.inventory.asset_owners import lookup, match_text

    users, groups = await lookup(db, [default])
    ref = match_text(default, users, groups)
    if ref is None:
        return Route()
    if ref.group_id is not None:
        team = (await teams_by_id(db, [ref.group_id])).get(ref.group_id)
        return Route(None, FROM_DEFAULT, team=team) if team is not None else Route()
    return Route(ref.user_id, FROM_DEFAULT) if ref.user_id is not None else Route()


async def route_for_signal(db: AsyncSession, signal: Any, case: Any = None) -> Route:
    """The :class:`Route` of a case opened from *signal* (#2560, its team #2577, references #5148)."""
    from app.services.ctem_case_signal_devices import signal_names

    org = getattr(signal, "organization_id", None)
    named = await signal_names(db, org, [signal]) if signal is not None else None
    extra = named.routing() if named is not None else {}
    names = named.every() if named is not None and extra else await case_asset_names(db, signal, case)
    default = await default_owner(db, org)
    return await route_case(db, org, names, default=default, **extra)


def _team_rows(rows: Iterable[tuple[Any, Any, Any]]) -> dict[Any, Team]:
    found: dict[Any, Team] = {}
    for group_id, name, _user_id in rows:
        found.setdefault(group_id, Team(group_id, str(name)))
    return found


async def team_people(db: AsyncSession, where: Any) -> list[tuple[Any, Any, Any]]:
    """``(group id, group name, user id)`` of the active managers, then the active members, of the groups *where* selects.

    The people who act for a team owner (#5271): its managers first, then its members, each by
    account creation then id.
    """
    from app.models.group import Group, GroupManager, GroupMember
    from app.models.user import User

    order = (User.created_at.asc(), User.id.asc())
    rows: list[tuple[Any, Any, Any]] = []
    for link in (GroupManager, GroupMember):
        result = await db.execute(
            select(Group.id, Group.name, User.id)
            .join(link, link.group_id == Group.id)
            .join(User, User.id == link.user_id)
            .where(where, User.is_active.is_(True))
            .order_by(*order)
        )
        rows.extend(tuple(r) for r in result.all())
    return rows


async def teams_by_id(db: AsyncSession, group_ids: Sequence[uuid.UUID]) -> dict[uuid.UUID, Team]:
    """Group id -> :class:`Team`, for the platform groups *group_ids* with an active manager or member (#5148).

    ``{}`` when no id is given (no read).
    """
    from app.models.group import Group

    if not group_ids:
        return {}
    return _team_rows(await team_people(db, Group.id.in_(sorted(set(group_ids)))))


async def team_of(db: AsyncSession, group_id: uuid.UUID) -> Team | None:
    """The :class:`Team` of one platform group a person gives a case to (#5246); ``None`` when it cannot own one.

    ``None`` for a group with no active manager or member, or no group at all.
    """
    return (await teams_by_id(db, [group_id])).get(group_id)


async def teams_of_person(db: AsyncSession, user_id: uuid.UUID) -> list[str]:
    """The ids of the groups *user_id* manages or belongs to (#5271): the teams whose cases are theirs too."""
    from app.models.group import GroupManager, GroupMember

    found: dict[str, None] = {}
    for link in (GroupManager, GroupMember):
        result = await db.execute(select(link.group_id).where(link.user_id == user_id))
        found.update((str(gid), None) for gid in result.scalars().all())
    return list(found)


async def team_member_ids(db: AsyncSession, group_id: uuid.UUID) -> list[uuid.UUID]:
    """The active managers, then the active members, of *group_id*, each once (#5271): who acts for a team owner."""
    from app.models.group import Group

    return list(dict.fromkeys(row[2] for row in await team_people(db, Group.id == group_id)))


async def team_owners(db: AsyncSession, names: Sequence[str]) -> dict[str, Team]:
    """Lower-cased group name -> :class:`Team`, for the platform groups *names* name with an active member (#2577).

    The decider fallback's one decide group (#4963). ``{}`` when no name is given (no read).
    """
    from app.models.group import Group

    if not names:
        return {}
    return {
        _key(t.name): t for t in _team_rows(await team_people(db, func.lower(Group.name).in_(list(names)))).values()
    }


#: The canonical assets each affected name names, by the name as given (#5924).
AssetsByName = dict[str, set[uuid.UUID]]


async def _case_assets(
    db: AsyncSession,
    organization_id: uuid.UUID,
    names: Sequence[str],
    *,
    also: Sequence[uuid.UUID] = (),
    reads: OwnerReads | None = None,
) -> tuple[list[uuid.UUID], dict[uuid.UUID, int], dict[uuid.UUID, set[uuid.UUID]], AssetsByName]:
    """The canonical assets of the affected *names*, their criticality rank, the groups each never inherits from,
    and the assets each name's records belong to (#5924).

    A record of a kind the group's other members are not (a web application in a dynamic endpoints
    group) never takes that group's owner (#5114, :func:`foreign_member`): an asset all of whose
    records in a group are foreign there is excluded from it.

    *also* are the assets the names match otherwise than by a record's name (an FQDN, another spelling,
    #6596): their owners count too. *reads* are the organization's reads the cases of one pass share.
    """
    from app.models.organization_asset_record import OrganizationAssetGroupMember, OrganizationAssetRecord

    record, member = OrganizationAssetRecord, OrganizationAssetGroupMember
    named: dict[str, list[str]] = {}
    for n in names:
        named.setdefault(_key(n)[:200], []).append(n)
    keys = list(named)
    asset_of: dict[uuid.UUID, uuid.UUID] = {}
    category_of: dict[uuid.UUID, str] = {}
    rank: dict[uuid.UUID, int] = {}
    by_name: AssetsByName = {}
    for record_id, asset_id, category, criticality, *name_key in (
        await db.execute(
            select(record.id, record.asset_id, record.category, record.criticality, record.name_key).where(
                record.organization_id == organization_id,
                or_(record.name_key.in_(keys), record.asset_id.in_(list(also))) if also else record.name_key.in_(keys),
                record.asset_id.is_not(None),
            )
        )
    ).all():
        asset_of[record_id] = asset_id
        category_of[record_id] = str(category or "")
        rank[asset_id] = max(rank.get(asset_id, 0), criticality_rank(criticality))
        for name in named.get(str(name_key[0]) if name_key else "", ()):
            by_name.setdefault(name, set()).add(asset_id)
    exclude: dict[uuid.UUID, set[uuid.UUID]] = {}
    if not asset_of:
        return [], rank, exclude, by_name
    members: dict[uuid.UUID, set[uuid.UUID]] = {}
    for group_id, record_id in (
        await db.execute(select(member.group_id, member.record_id).where(member.record_id.in_(list(asset_of))))
    ).all():
        members.setdefault(group_id, set()).add(record_id)
    typed = [
        g
        for g, ids in members.items()
        if any((category_of.get(r) or UNTYPED_CATEGORY).lower() != UNTYPED_CATEGORY for r in ids)
    ]
    if typed:
        others: dict[uuid.UUID, set[str]] = {}
        if reads is not None:
            held = await _group_categories(db, organization_id, reads)
            for g in typed:
                own_records = Counter(category_of[r] for r in members[g])
                others[g] = {c for c, n in held.get(g, {}).items() if n > own_records[c]}
        else:
            for group_id, category in (
                await db.execute(
                    select(member.group_id, record.category)
                    .join(record, record.id == member.record_id)
                    .where(member.group_id.in_(typed), member.record_id.not_in(list(asset_of)))
                    .distinct()
                )
            ).all():
                others.setdefault(group_id, set()).add(str(category or ""))
        for g in typed:
            kept: dict[uuid.UUID, bool] = {}
            for r in members[g]:
                own = not foreign_member(category_of.get(r), others.get(g, ()))
                kept[asset_of[r]] = kept.get(asset_of[r], False) or own
            for asset_id, keep in kept.items():
                if not keep:
                    exclude.setdefault(asset_id, set()).add(g)
    return list(dict.fromkeys(asset_of.values())), rank, exclude, by_name


async def _group_categories(
    db: AsyncSession, organization_id: uuid.UUID, reads: OwnerReads
) -> dict[uuid.UUID, dict[str, int]]:
    """How many records of each category each group of *organization_id* holds, read once per *reads* (#6596)."""
    from app.models.organization_asset_record import OrganizationAssetGroupMember, OrganizationAssetRecord

    if organization_id not in reads.categories:
        record, member = OrganizationAssetRecord, OrganizationAssetGroupMember
        rows = await db.execute(
            select(member.group_id, record.category, func.count(func.distinct(record.id)))
            .join(record, record.id == member.record_id)
            .where(record.organization_id == organization_id)
            .group_by(member.group_id, record.category)
        )
        found: dict[uuid.UUID, dict[str, int]] = {}
        for group_id, category, count in rows.all():
            of_group, name = found.setdefault(group_id, {}), str(category or "")
            of_group[name] = of_group.get(name, 0) + int(count)
        reads.categories[organization_id] = found
    return reads.categories[organization_id]


async def host_candidates(
    db: AsyncSession, organization_id: uuid.UUID, names: Sequence[str]
) -> dict[str, tuple[str, ...]]:
    """Per affected name, the inventory assets it matches, by id (#5924, #6596); a name matching none is left out.

    :func:`~app.services.ctem_case_assets.name_candidates`, the lookup the case page folds its assets with, over
    the identifier index this worker holds (#6303). ``{}`` when the inventory cannot be read.
    """
    from app.services.ctem_case_assets import name_candidates
    from app.services.ctem_cases_source import held_identifier_index

    try:
        found = await name_candidates(db, organization_id, names, index=await held_identifier_index(organization_id))
    except Exception:  # the inventory never breaks a read
        logger.info("CTEM case hosts unavailable", exc_info=True)
        return {}
    return {name: tuple(asset_id for asset_id, _label in hits) for name, hits in found.items()}


def host_assets(hosts: AffectedHosts, by_name: AssetsByName, assets: Iterable[uuid.UUID]) -> list[HostAssets]:
    """Each host's :data:`HostAssets` among the case's *assets*, the records of its names included (pure, #6596)."""
    ids = {str(a): a for a in assets}
    out: list[HostAssets] = []
    for host in hosts.hosts:
        named = sorted(str(a) for n in host.names for a in by_name.get(n, ()))
        held = tuple(ids[a] for a in dict.fromkeys([*(str(c) for c in host.candidates), *named]) if a in ids)
        out.append((ids.get(str(host.asset)), held))
    return out


def owner_event(case_id: uuid.UUID, route: Route, *, now: Any, actor: str, previous: str | None = None) -> Any:
    """The ``owner`` case event a routing writes: the reason, and the routing version and contributors as evidence.

    *previous* is the :func:`owner_value` of the owner before the routing.
    """
    from app.models.ctem_case import CtemCaseEvent

    return CtemCaseEvent(
        case_id=case_id,
        actor=actor,
        kind="owner",
        at=now,
        from_value=previous,
        to_value=owner_value(route.owner, route.team_id),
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
    ``kept``, ``team`` (``team_id``) when a person gave the case to a team (#5355), or ``person``
    when a person set or cleared the owner; ``None`` when the reason is none of these. An event
    written before the basis was stored is read from its reason.

    ``owner_route`` (#5355) is the one line of why: the routing ``version`` that wrote it (``None``
    for a person's change or an event older than the stored version), whether it is a ``fallback``
    (no asset or asset group owner found), and ``set_by``, the person who set it (``None`` for the
    routing).
    """
    for event in events:
        if getattr(event, "kind", None) != "owner":
            continue
        contributors: list[dict[str, Any]] = []
        basis: Any = None
        try:
            value = json.loads(getattr(event, "evidence", None) or "")
        except ValueError:
            value = None
        if isinstance(value, Mapping):
            contributors = [
                {
                    # A person (user_id) or a team (group_id) owning some of the case's assets (#5271).
                    "user_id": str(c["user_id"]) if c.get("user_id") else None,
                    "group_id": str(c["group_id"]) if c.get("group_id") else None,
                    "via": str(c.get("via") or ""),
                    # The asset group as data (#2571): the UI never shows the stored sentence.
                    "group": _contributor_group(c.get("via")),
                }
                for c in value.get("contributors") or []
                if isinstance(c, Mapping) and (c.get("user_id") or c.get("group_id"))
            ]
            basis = value.get("basis") if isinstance(value.get("basis"), Mapping) else None
            if basis is not None and basis.get("unreconciled"):
                # #6682: the note says what the names are today, whenever the event was written.
                basis = {**basis, "unreconciled_note": UNRECONCILED_NOTE}
        reason = getattr(event, "reason", None)
        if basis is None:
            basis = basis_of(reason)
        actor = getattr(event, "actor", system_actor)
        to_value = str(getattr(event, "to_value", None) or "")
        team_id = to_value[len("group:") :] if to_value.startswith("group:") else None
        if basis is None and actor != system_actor:
            # #5355: a person who gave the case to a team says so, never a bare "person" next to a team owner.
            basis = {"kind": "team", "team_id": team_id} if team_id else {"kind": "person"}
        version = value.get("route") if isinstance(value, Mapping) else None
        kind = basis.get("kind") if isinstance(basis, Mapping) else None
        route = {
            "version": version if isinstance(version, int) and not isinstance(version, bool) else None,
            "fallback": kind in FALLBACK_BASES if kind else None,
            "set_by": None if actor == system_actor or kind in ROUTED_BASES else actor,
        }
        return {
            "owner_reason": worded(reason),
            "owner_basis": basis,
            "owner_contributors": contributors,
            "owner_route": route,
        }
    return {"owner_reason": None, "owner_basis": None, "owner_contributors": [], "owner_route": None}


#: The bases a routing found no asset or asset group owner for (#5355): the line reads "Fallback".
FALLBACK_BASES = frozenset({"default", "decider", "kept"})
#: The bases only the routing writes (#5355): their event never names a person who set the owner.
ROUTED_BASES = frozenset({"asset_group", "asset", "primary_asset", "default", "decider", "kept"})


#: The routing steps the CTEM settings list (#4963), in order, then a person's choice and the rest. Since #5148
#: ``primary_asset`` counts only the open cases routed by an older version, until the next re-route.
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
        # #5148: an owner set on the asset itself is the inventory step, counted with the asset group owners.
        kind = "asset_group" if kind == "asset" else kind
        # #5355: a case a person gave to a team is a person's choice.
        kind = "person" if kind == "team" else kind
        counts[kind if kind in counts else "other"] += 1
        seen += 1
    counts["other"] += max(open_cases - seen, 0)
    return counts


async def routing_overview(db: AsyncSession, organization_id: uuid.UUID | None) -> dict[str, Any]:
    """The case routing the CTEM settings show (#4963): the default owner and the open cases per basis.

    ``{default_owner, seed, decide_groups, open, counts}``: *default_owner* the stored setting (``""``
    when never set), *seed* the ``CTEM_CASE_DEFAULT_OWNER`` value used in its place, *decide_groups*
    the names of the groups carrying ``ctem.cases.decide``, *counts* :func:`count_bases`.
    """
    from app.models.ctem_case import OPEN_STATES, CtemCase, CtemCaseEvent
    from app.models.group import Group
    from app.services.organization.profile import current_version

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
    from app.services.ctem_access import decide_groups_query

    deciding = decide_groups_query().with_only_columns(Group.id).order_by(None)
    groups = (
        await db.execute(select(Group.name).where(Group.id.in_(deciding)).order_by(func.lower(Group.name)))
    ).scalars()
    from app.services.domain_settings import stored_profile

    row = await current_version(db, organization_id)
    profile = await stored_profile(db, row)
    stored = str(profile.get("case_default_owner") or "").strip() if isinstance(profile, Mapping) else ""
    return {
        "default_owner": stored,
        "seed": default_owner_email(),
        "decide_groups": [str(name) for name in groups if name],
        "open": open_cases,
        "counts": count_bases(events, open_cases),
    }


def routed_mark(route: Route, fingerprint: str) -> str:
    """The routing mark a case keeps after *route* (pure): :data:`ROUTED`, or with the owners' *fingerprint*.

    A case routed to an asset or asset group owner is settled for this routing
    version; one routed to a fallback (or kept) carries the fingerprint of its
    organization's owners, so only a change of those owners routes it again.
    """
    return ROUTED if not route.fallback else f"{ROUTED}:{fingerprint}"


def fingerprint_of(owners: Iterable[tuple[object, object, object, object]], default: str | None = None) -> str:
    """A short digest of an organization's owners (pure, #5148): ``(kind, key, user id, group id)`` per owner row.

    The default case owner counts too (*default*, the environment seed when ``None``), so a change
    of the setting routes the open fallback cases again (#4963). The order of the rows never
    matters: a sync that suggests the same owners again keeps it.
    """
    rows = sorted(
        {(str(k), str(s), str(u or ""), str(g or "")) for k, s, u, g in owners if u is not None or g is not None}
    )
    fallback = _key(default) if default is not None else default_owner_email()
    text = json.dumps([rows, fallback], separators=(",", ":"))
    return hashlib.sha256(text.encode()).hexdigest()[:16]


async def owner_fingerprint(db: AsyncSession, organization_id: uuid.UUID | None) -> str | None:
    """The :func:`fingerprint_of` of *organization_id*'s owners, ``None`` when they cannot be read."""
    from app.models.organization_asset_owner import OrganizationAssetOwner

    row = OrganizationAssetOwner
    try:
        async with db.begin_nested():
            rows = (
                await db.execute(
                    select(row.subject_kind, row.subject_key, row.owner_user_id, row.owner_group_id).where(
                        row.organization_id == organization_id
                    )
                )
            ).all()
    except Exception:
        logger.info("CTEM asset owners unavailable", exc_info=True)
        return None
    default = await default_owner(db, organization_id)
    return fingerprint_of(((k, s, u, g) for k, s, u, g in rows), default)


async def route_open_cases(
    db: AsyncSession, *, now: Any, actor: str = "system", limit: int = ROUTE_BATCH, deadline: float | None = None
) -> int:
    """Route each open case the system owns (or nobody owns) whose routing mark is stale; how many events written.

    Without *deadline* the caller commits. With one (a ``time.monotonic()`` value, #6596) each case is committed
    as it is routed and the pass stops before the next case past it, one case at least: a stop or a cancellation
    keeps every case routed before it, and the next pass goes on with the others, their mark still stale. Each
    case is then read again under its row lock, so a case another writer holds, a person took or somebody closed
    since the batch was read is left alone. A case where a person ever set or cleared the owner (an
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
    from sqlalchemy import and_, exists

    from app.models.ctem_case import OPEN_STATES, CtemCase, CtemCaseEvent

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
    defaults_by_org: dict[Any, str] = {}
    reads = OwnerReads()
    decider = await decider_owner(db)
    count = 0
    for position, case in enumerate(cases):
        if deadline is not None:
            if position:
                await db.commit()
                if time.monotonic() >= deadline:
                    logger.info("CTEM case owners: deadline reached, %d of %d cases routed", position, len(cases))
                    return count
            still = select(CtemCase).where(CtemCase.id == case.id, *open_cases, ~settled)
            still = still.with_for_update(skip_locked=True, key_share=True).execution_options(populate_existing=True)
            if (await db.execute(still)).scalar_one_or_none() is None:
                continue
        names, pinned = await _routing_names(db, case, await _asset_signals(db, case.id))
        org = case.organization_id
        if org not in defaults_by_org:
            defaults_by_org[org] = await default_owner(db, org)
        route = await route_case(db, org, names, decider=decider, default=defaults_by_org[org], reads=reads, **pinned)
        mark = marks.get(org)
        if getattr(case, "remediation_kind", None) == "patch":
            # #5924: a rule-made title counted names; the re-route re-states it over distinct hosts.
            from app.services.ctem_patch_case_title import retitle_patch_case

            await retitle_patch_case(db, case, now=now)
        if route.empty:  # nobody to route to: the current owner stays (none included).
            case.owner_routed = routed_mark(Route(reason=FROM_KEPT), mark.split(":", 1)[1] if mark else "unread")
            continue
        case.owner_routed = routed_mark(route, mark.split(":", 1)[1]) if mark else routed_mark(route, "unread")
        team_before = getattr(case, "owner_group_id", None)
        same = route.owner == case.owner_user_id and route.team_id == team_before
        if same and not await _basis_changed(db, case.id, route, actor):
            continue  # the same owner on the same basis: nothing changed, nothing recorded.
        previous = owner_value(case.owner_user_id, team_before)
        db.add(owner_event(case.id, route, now=now, actor=actor, previous=previous))
        case.owner_user_id = route.owner
        case.owner_group_id = route.team_id
        # #5151: the pending decision cards follow the routed owner (damped).
        from app.services import ctem_decision_routing as decision_routing

        await decision_routing.move_pending_cards(db, case, now=now)
        count += 1
    return count


async def _asset_signals(db: AsyncSession, case_id: Any) -> Sequence[Any]:
    """What names an asset in every signal of the case, oldest first (#6596).

    Every signal, as the title reads them: a capped read gave the owner ratio another device count.
    """
    from app.models.ctem_signal import CtemSignal as S
    from app.services.ctem_object_references import reference_evidence

    query = select(
        S.id,
        S.source_provider,
        S.source_external_id,
        S.subject_kind,
        S.subject_ref,
        S.decision,
        reference_evidence(),
        # #6688: what names the device by the id its source gives it.
        S.evidence["device_id"].label("device_id"),
        S.evidence["assets"].label("device_assets"),
    ).where(S.case_id == case_id)
    return (await db.execute(query.order_by(S.created_at.asc(), S.id.asc()))).all()


async def _routing_names(db: AsyncSession, case: Any, signals: Sequence[Any]) -> tuple[list[str], dict[str, Any]]:
    """The affected asset names a routing reads for *case* from its *signals* (#5145, #5114), and what decides them.

    The names are those of the case page: a device its source names by id has a name of its own (#6688).
    """
    from app.services.ctem_case_signal_devices import signal_names

    # #5145: the assets the case page shows, the gate decision's matched hosts included.
    named = await signal_names(db, getattr(case, "organization_id", None), signals)
    names = named.every()
    if not names:  # #5114: the signals' own assets first, the product's installs only without them
        names += await case_asset_names(db, None, case)
    return names, named.routing()


async def newest_owner_event(db: AsyncSession, case_id: Any) -> Any:
    """The newest ``owner`` event of the case, ``None`` when it has none."""
    from app.models.ctem_case import CtemCaseEvent

    event = CtemCaseEvent
    return (
        await db.execute(
            select(event).where(event.case_id == case_id, event.kind == "owner").order_by(event.at.desc()).limit(1)
        )
    ).scalar_one_or_none()


async def merged_owner_event(db: AsyncSession, case: Any, kept: Any, *, now: Any, actor: str = "system") -> Any:
    """The ``owner`` event that re-states the survivor's basis after a merge (#5460); ``None`` when none is owed.

    A merge moves the folded cases' ``owner`` events to the survivor with their own ``at``, so the
    newest of them would explain an owner the survivor never took. The owner columns never change
    (no ``ctem_case.owner_changed``, #5363): the event's ``from`` and ``to`` are both the current owner.
    *kept* is the survivor's newest ``owner`` event read before the merge. An owner the routing gave
    (*kept* by *actor*, or no event) is routed again over the union of the members: its basis is
    recorded when it lands on the same owner; otherwise, and for an owner a person set, *kept* is
    re-stated as it was. A fallback route (no asset owner read) never replaces a basis the survivor had.
    Nothing when the survivor had no event and the routing finds no same owner.
    """
    from app.models.ctem_case import CtemCaseEvent

    current = owner_value(getattr(case, "owner_user_id", None), getattr(case, "owner_group_id", None))
    if kept is None or getattr(kept, "actor", None) == actor:
        names, pinned = await _routing_names(db, case, await _asset_signals(db, case.id))
        org = getattr(case, "organization_id", None)
        route = await route_case(db, org, names, default=await default_owner(db, org), **pinned)
        if (
            (kept is None or not route.fallback)
            and not route.empty
            and owner_value(route.owner, route.team_id) == current
        ):
            return owner_event(case.id, route, now=now, actor=actor, previous=current)
    if kept is None:
        return None
    return CtemCaseEvent(
        case_id=case.id,
        actor=kept.actor,
        kind="owner",
        at=now,
        from_value=current,
        to_value=current,
        reason=kept.reason,
        evidence=kept.evidence,
    )


async def _basis_changed(db: AsyncSession, case_id: Any, route: Route, actor: str) -> bool:
    """Whether the newest ``owner`` event *actor* wrote on the case names another basis than *route* (#5125).

    Another reason, or other unreconciled names or another note on them (#6596). ``False`` when the case has no
    such event: a case the system never explained gets no event here.
    """
    from app.models.ctem_case import CtemCaseEvent

    event = CtemCaseEvent
    rows = (
        await db.execute(
            select(event.reason, event.evidence)
            .where(event.case_id == case_id, event.kind == "owner", event.actor == actor)
            .order_by(event.at.desc())
            .limit(1)
        )
    ).all()
    if not rows or rows[0][0] is None:
        return False
    reason, evidence = rows[0]
    # #6724: an older wording of the same count is not another reason: no case gets an event for it.
    return bool(
        worded(reason) != worded(route.reason) or _unreconciled_of(evidence) != _unreconciled_of(route.evidence())
    )


def _unreconciled_of(evidence: object) -> tuple[list[str], str]:
    """The unreconciled names and their note an ``owner`` event's *evidence* carries (pure, #6596)."""
    try:
        value = json.loads(str(evidence or ""))
    except ValueError:
        value = None
    basis = value.get("basis") if isinstance(value, Mapping) else None
    if not isinstance(basis, Mapping):
        return [], ""
    return sorted(str(n) for n in basis.get("unreconciled") or ()), str(basis.get("unreconciled_note") or "")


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


async def backfill_owners(db: AsyncSession, *, now: Any, actor: str = "system", deadline: float | None = None) -> int:
    """The case sweep's owner pass (#2452, #2560): :func:`route_open_cases`. The caller commits its last case."""
    return await route_open_cases(db, now=now, actor=actor, deadline=deadline)
