# SPDX-License-Identifier: Apache-2.0

"""CTEM Cases: the products the scope gate verified, read on a patch case's own members (#6661).

A patch case reads the inventory under the product names of its fix map. An advisory may name the product
otherwise (``Linux``) than the inventory does (``kernel``): the member then read "product not seen" although the
scope gate had opened the case on that very row. This module reads the members under the gate's names too.

- The names are the ``software`` of the hops with ``version_verified`` true in the decisions of the case's
  signals (:func:`verified_products`), never a name match alone. A decision keeps ten hops at most
  (``ctem_scope_gate.PRIMARY_ASSET_HOPS_KEPT``), so every name is read on every member, not only on the
  asset its hop cites.
- They are read on the members only: a gate name never brings another asset into the case.
- A row a fix-map name already read on the member keeps that result. Any other row is compared with the fix
  only when it is known which one applies (:func:`fix_of`). A distribution's own build
  (:func:`is_distribution_build`) never is: distributions backport fixes under their own numbering, so its
  number says neither below nor on the upstream fix. It is ``not_comparable``.
- A product with no fix of the case that applies to it says nothing against the products that have one (#6757): it
  is listed on the member and decides only when nothing else does (``defers``). Unless a hop proved its installed
  version affected (:data:`_AFFECTED_VERSION`): the member is then never on the fix, and the row names the product.
- A hop whose reference is an operating system proved that system, whatever installed product it cites: a device's
  OS build is no version of an application whose name holds the word (:func:`_proved`).
- A member a kept hop cites, on which nothing is found, is a disagreement between the two reads: it is
  ``not_comparable`` too, unless a software reading of the asset newer than the decision no longer lists the
  product. It is then gone.
"""

from __future__ import annotations

import asyncio
import re
import uuid
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.organization_asset import OrganizationAsset
from app.services import ctem_case_plan_reads as plan_reads

#: Why a distribution's own build is not compared with an upstream fix.
DISTRIBUTION_BUILD = "distribution build: fixes are backported under its own numbering"
#: Why a product only the gate names, with no fix of the case that applies to it, is not compared.
FIX_NOT_KNOWN_FOR_PRODUCT = "fix not known for this product"
#: Why a member the gate verified the product on is not set apart when the inventory read does not find it.
GATE_DISAGREES = "verified by the scope gate, not found by the inventory read"
#: ``version_basis`` of a hop verified against the CVE's own fix.
_BELOW_FIX = "below_fix"
#: The bases that compared the installed version with the CVE's fix, affected version or affected range. A label that
#: names the release (``release_named``) or a version nobody read (``unread``) compared nothing.
_AFFECTED_VERSION = frozenset({_BELOW_FIX, "exact", "range"})

_DISTRIBUTION_VENDORS = re.compile(
    r"^(red ?hat|canonical|ubuntu|debian|(open)?suse|fedora|centos|rocky|alma ?linux|alpine|arch ?linux"
    r"|amazon ?linux|oracle ?linux|gentoo)\b"
)
#: An epoch, a package revision (``-427.85.1``, ``-r2``) or a distribution's tag (``.el9_4``, ``+deb12u1``).
_DISTRIBUTION_VERSION = re.compile(
    r"^\d+:|-r?\d|(?:^|[.+~_-])(?:el|fc|amzn|azl|cm|deb|ubuntu|sles?|lp|oe|mga)\d|ubuntu"
)

State = dict[str, Any]


@dataclass(frozen=True)
class GateProducts:
    """What the decisions of a case's signals verified."""

    #: Inventory label -> whether a hop verified it against the CVE's fix.
    labels: Mapping[str, bool] = field(default_factory=dict)
    #: Asset key -> the labels kept hops verified on it, each with the time of its newest decision.
    cited: Mapping[str, Mapping[str, datetime | None]] = field(default_factory=dict)
    #: The labels a hop proved at an affected version (#6757).
    affected: frozenset[str] = frozenset()


def _key(value: Any) -> str:
    return " ".join(str(value or "").split()).casefold()


def _aware(value: Any) -> datetime | None:
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value)
        except ValueError:
            return None
    if not isinstance(value, datetime):
        return None
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def _hops(decision: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    """The hops a decision keeps: those of its reconcile and the chains of its scope sources."""
    reconcile, scope = decision.get("reconcile"), decision.get("scope")
    kept: list[Any] = []
    if isinstance(reconcile, Mapping) and isinstance(reconcile.get("primary_assets"), list):
        kept += reconcile["primary_assets"]
    sources = scope.get("sources") if isinstance(scope, Mapping) else None
    for source in sources if isinstance(sources, list) else ():
        if isinstance(source, Mapping) and isinstance(source.get("chain"), list):
            kept += source["chain"]
    return [hop for hop in kept if isinstance(hop, Mapping)]


def _proved(hop: Mapping[str, Any]) -> str:
    """The product *hop* verified: its ``software``, or the operating system its reference names when it cites another."""
    from app.services.ctem_case_versions import os_family_of
    from app.services.ctem_primary_assets import software_family

    label = str(hop.get("software") or "").strip()
    system = software_family(str(hop.get("reference") or ""))
    if label and os_family_of(system) and not os_family_of(software_family(label)):
        return system
    return label


def verified_products(decisions: Iterable[Any]) -> GateProducts:
    """The products and assets the version-verified hops of *decisions* name (pure)."""
    affected: set[str] = set()
    labels: dict[str, bool] = {}
    cited: dict[str, dict[str, datetime | None]] = {}
    for decision in decisions:
        if not isinstance(decision, Mapping):
            continue
        at = _aware(decision.get("decided_at"))
        for hop in _hops(decision):
            if hop.get("version_verified") is not True or not (label := _proved(hop)):
                continue
            if hop.get("version_basis") in _AFFECTED_VERSION:
                affected.add(label)
            labels[label] = labels.get(label, False) or hop.get("version_basis") == _BELOW_FIX
            if asset := _key(hop.get("asset")):
                held = cited.setdefault(asset, {})
                known = held.get(label)
                held[label] = max(known, at) if known and at else at or known
    return GateProducts(labels, cited, frozenset(affected))


async def of_case(db: AsyncSession, case: Any) -> GateProducts:
    """:func:`verified_products` over the signals of *case* (one read). Raises when they cannot be read."""
    from app.models.ctem_signal import CtemSignal

    async with db.begin_nested():
        found = await db.execute(select(CtemSignal.decision).where(CtemSignal.case_id == case.id))
        return verified_products([decision for (decision,) in found.all()])


def is_distribution_build(vendor: Any, version: Any) -> bool:
    """Whether *version* is a distribution's own package build, by its vendor or by how it is written (pure)."""
    from app.services.ctem_case_versions import publisher_key

    return bool(
        _DISTRIBUTION_VENDORS.match(publisher_key(vendor).replace("_", " "))
        or _DISTRIBUTION_VERSION.search(str(version or "").strip().lower())
    )


def fix_of(label: str, below_fix: bool, products: Iterable[tuple[str, str | list[str]]]) -> str | list[str] | None:
    """The fix of the case that applies to a product the gate names *label*, ``None`` when none is known to (pure).

    The one product of the fix map that names it; else the case's only fix, when the gate verified *label*
    against the CVE's fix (*below_fix*).
    """
    from app.services.ctem_primary_assets import names_product

    pairs = list(products)
    named = [fixed for product, fixed in pairs if names_product(product, label)]
    if len(named) == 1:
        return named[0]
    return pairs[0][1] if below_fix and len(pairs) == 1 else None


def member_states(
    label: str,
    fixed: str | list[str] | None,
    rows: Iterable[Mapping[str, Any]],
    flaw: Any = None,
    *,
    affected: bool = False,
) -> dict[str, State]:
    """Per asset name key, the state of the product the gate names *label*, as ``patch_product_states`` (pure).

    #6757: with no fix known, the state ``defers`` to the member's other products, unless the gate proved the product
    at an *affected* version: it then carries ``affected_no_fix``.
    """
    from app.services import ctem_case_versions as versions

    matching = [r for r in rows if versions.row_matches(label, r)]
    packaged = {
        _key(r.get("name"))
        for r in versions.newest_readings(matching)
        if is_distribution_build(r.get("vendor"), r.get("version"))
    }
    states = versions.patch_product_states(label, fixed, matching, flaw or versions.NO_FLAW)
    for name, state in states.items():
        seen = state["seen"]
        if name in packaged:
            seen["status"], seen["status_reason"] = "not_comparable", DISTRIBUTION_BUILD
        elif not seen.get("status"):
            seen["status"], seen["status_reason"] = "not_comparable", FIX_NOT_KNOWN_FOR_PRODUCT
            seen["affected_no_fix" if affected else "defers"] = True
    return states


def disagreement(asset_id: str, shown: str) -> State:
    """The state of a member the gate verified the product on and the inventory read does not find it on (pure)."""
    seen = {
        "asset_id": asset_id,
        "versions": [],
        "sources": [],
        "status": "not_comparable",
        "status_reason": GATE_DISAGREES,
    }
    return {"seen": seen, "shown": shown, "reading": None, "older": []}


async def software_read_at(db: AsyncSession, organization_id: Any, asset_ids: Iterable[str]) -> dict[str, datetime]:
    """Per asset id, when its installed software was last read; an asset with no dated software is left out."""
    from app.models.organization_asset import OrganizationAssetSoftware as Soft

    ids = [uuid.UUID(str(a)) for a in dict.fromkeys(asset_ids)]
    if not ids:
        return {}
    rows = await db.execute(
        select(Soft.asset_id, func.max(Soft.last_seen_at))
        .where(Soft.organization_id == organization_id, Soft.asset_id.in_(ids))
        .group_by(Soft.asset_id)
    )
    return {str(asset_id): at for asset_id, seen in rows.all() if (at := _aware(seen)) is not None}


async def with_software_listed(db: AsyncSession, organization_id: Any, asset_ids: Iterable[str]) -> set[str]:
    """The *asset_ids* the inventory lists any software on, dated or not (#6772).

    :func:`software_read_at` answers when, and leaves out an asset whose software has no date: its software was
    read all the same.
    """
    from app.models.organization_asset import OrganizationAssetSoftware as Soft

    ids = [uuid.UUID(str(a)) for a in dict.fromkeys(asset_ids)]
    if not ids:
        return set()
    listed = select(Soft.asset_id).where(Soft.organization_id == organization_id, Soft.asset_id == OrganizationAsset.id)
    rows = await db.execute(
        select(OrganizationAsset.id).where(
            OrganizationAsset.organization_id == organization_id, OrganizationAsset.id.in_(ids), listed.exists()
        )
    )
    return {str(asset_id) for (asset_id,) in rows.all()}


async def _listed_on_records(db: AsyncSession, organization_id: Any, asset_ids: Iterable[str]) -> dict[str, set[str]]:
    """Per asset id, the product keys its source records list, the other place the gate reads a label from."""
    from app.models.organization_asset_record import OrganizationAssetRecord as Record
    from app.services.ctem_primary_assets import _record_products

    ids = [uuid.UUID(str(a)) for a in asset_ids]
    rows = await db.execute(
        select(Record.asset_id, Record.fields, Record.category).where(
            Record.organization_id == organization_id, Record.asset_id.in_(ids)
        )
    )
    out: dict[str, set[str]] = {}
    for asset_id, fields, category in rows.all():
        out.setdefault(str(asset_id), set()).update(_record_products(dict(fields or {}), category=category))
    return out


async def _asset_names(db: AsyncSession, organization_id: uuid.UUID, asset_ids: Iterable[str]) -> dict[str, str]:
    asset = OrganizationAsset
    wanted = [uuid.UUID(a) for a in asset_ids]
    found = await db.execute(
        select(asset.id, asset.name).where(asset.organization_id == organization_id, asset.id.in_(wanted))
    )
    return {str(asset_id): str(name or "") for asset_id, name in found.all()}


async def read_on_members(
    db: AsyncSession,
    case: Any,
    gate: GateProducts,
    *,
    names: Iterable[str],
    products: Iterable[tuple[str, str | list[str]]],
    plan: Iterable[str],
    seen: Iterable[str],
    pinned: Mapping[str, str] | None = None,
    flaw: Any = None,
) -> list[tuple[str, str | list[str] | None, dict[str, State]]]:
    """``(label, fix, states)`` of each product of *gate* on the members *names* of *case*.

    *products* is the case's fix map, *plan* the labels it was read under and *seen* the ids of the member assets
    that read found a product on. *pinned* are the members a device id decided, by name, each with its asset (#6688).
    *flaw* is what the sources state on the case (``ctem_case_versions.CaseFlaw``).
    Raises when the inventory cannot be read.
    """
    from app.services import ctem_case_versions as versions
    from app.services.ctem_case_assets import lookup_names
    from app.services.ctem_primary_assets import is_family_word

    members = list(dict.fromkeys(_key(n) for n in names if _key(n)))
    if not gate.labels or not members:
        return []
    found = await lookup_names(db, case.organization_id, members)
    if found is None:
        raise RuntimeError("the inventory names of the case's members could not be read")
    # A member is read under the name its asset has today; the answer keeps the name the case knows it by.
    held: dict[str, Mapping[str, Any]] = {
        name: hit for name in members if (hit := found[0].get(name[:300])) is not None
    }
    if pinned:
        named = await _asset_names(db, case.organization_id, pinned.values())
        held.update({n: {"asset_id": a, "name": named[a]} for n, a in pinned.items() if n in members and a in named})
    if not held:
        return []
    # Two names of the case may be one asset: both get what is read on it.
    member_of: dict[str, list[str]] = {}
    for name, hit in held.items():
        member_of.setdefault(str(hit["asset_id"]), []).append(name)
    asset_names = sorted({_key(hit["name"]) for hit in held.values()})
    already, covered, pairs = set(seen), list(plan), list(products)
    #: Asset id -> the gate's labels the inventory lists on it.
    found_on: dict[str, set[str]] = {}
    out: list[tuple[str, str | list[str] | None, dict[str, State]]] = []
    # An operating system is read on the assets' OS build, never as an installed product.
    installed = [label for label in sorted(gate.labels) if not versions.os_family_of(label)]
    async with db.begin_nested():
        read = await plan_reads.asset_rows(db, case.organization_id, installed, names=asset_names, case_id=case.id)
    for label in installed:
        rows = read[label]
        for row in rows:
            if versions.row_matches(label, row):
                found_on.setdefault(str(row.get("asset_id")), set()).add(label)
        kept = [
            {**row, "name": name}
            for row in rows
            if not (str(row.get("asset_id")) in already and any(versions.row_matches(known, row) for known in covered))
            for name in member_of.get(str(row.get("asset_id")), ())
        ]
        fixed = fix_of(label, gate.labels[label], pairs)
        affected = label in gate.affected
        if states := await asyncio.to_thread(member_states, label, fixed, kept, flaw, affected=affected):
            out.append((label, fixed, states))
    # #6757: the products that have a fix first, so one that only defers never dates nor decides before them.
    out.sort(key=lambda read_one: read_one[1] is None)
    already |= {str(state["seen"]["asset_id"]) for _label, _fixed, states in out for state in states.values()}
    lost: dict[str, dict[str, datetime | None]] = {}
    for name, hit in held.items():
        asset = str(hit["asset_id"])
        # A hop cites the asset by its inventory name, which may not be the name the case knows it by.
        cited = {**gate.cited.get(_key(hit["name"]), {}), **gate.cited.get(name, {})}
        # An OS family stays on the device's record whatever is patched: a product read on the member answers it.
        labels = {
            label: at
            for label, at in cited.items()
            if label not in found_on.get(asset, ())
            and not (asset in already and (versions.os_family_of(label) or is_family_word(label)))
        }
        if labels:
            lost[name] = labels
    if not lost:
        return out
    ids = [str(held[name]["asset_id"]) for name in lost]
    async with db.begin_nested():
        read_at = await software_read_at(db, case.organization_id, ids)
        listed = await _listed_on_records(db, case.organization_id, ids)
    for name, labels in lost.items():
        asset_id = str(held[name]["asset_id"])
        read = read_at.get(asset_id)
        for label, decided in labels.items():
            gone = read is not None and decided is not None and read > decided
            if not gone or _key(label) in listed.get(asset_id, ()):
                out.append((label, None, {name: disagreement(asset_id, str(held[name]["name"]))}))
                break
    return out


def as_answer(states: Mapping[str, State]) -> dict[str, Any]:
    """*states* as one product's ``running_versions`` answer read ``with_devices`` (pure)."""
    from app.services.ctem_case_versions import MAX_ROW_ASSET_IDS

    devices: dict[str, dict[str, Any]] = {}
    rows: dict[tuple[str, str | None, str], dict[str, Any]] = {}
    for state in states.values():
        seen = state["seen"]
        asset = str(seen["asset_id"])
        devices[asset] = {k: seen.get(k) for k in ("versions", "status", "sources", "also_reported", "defers")}
        for version in seen["versions"]:
            row = rows.setdefault(
                (version, seen.get("platform"), seen["status"]),
                {"ids": [], "sources": set(), "reason": seen.get("status_reason")},
            )
            row["ids"].append(asset)
            row["sources"].update(seen["sources"])
    return {
        "devices": devices,
        "versions": [
            {
                "version": version,
                "platform": platform,
                "asset_count": len(row["ids"]),
                "asset_ids": sorted(row["ids"])[:MAX_ROW_ASSET_IDS],
                "more_asset_ids": max(0, len(row["ids"]) - MAX_ROW_ASSET_IDS),
                "sources": sorted(row["sources"]),
                "status": status,
                **({"status_reason": row["reason"]} if row["reason"] else {}),
            }
            for (version, platform, status), row in rows.items()
        ],
    }
