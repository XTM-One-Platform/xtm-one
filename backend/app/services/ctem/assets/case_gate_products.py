# SPDX-License-Identifier: Apache-2.0

"""CTEM Cases: the products the scope gate verified, read on a patch case's own members (#6661).

A patch case reads the inventory under the product names of its fix map. An advisory may name the product
otherwise (``Linux``) than the inventory does (``kernel``): the member then read "product not seen" although the
scope gate had opened the case on that very row. This module reads the members under the gate's names too.

- The names are the ``software`` of the hops with ``version_verified`` true in the decisions of the case's
  signals (:func:`verified_products`), never a name match alone. A decision keeps ten hops at most
  (``scope_gate.PRIMARY_ASSET_HOPS_KEPT``), so every name is read on every member, not only on the
  asset its hop cites.
- They are read on the members only: a gate name never brings another asset into the case.
- A row a fix-map name already read on the member keeps that result. Any other row is compared with the fix
  only when it is known which one applies (:func:`fix_of`). A distribution's own build
  (:func:`is_distribution_build`) never is: distributions backport fixes under their own numbering, so its
  number says neither below nor on the upstream fix. It is ``not_comparable``.
- A product with no fix of the case that applies to it says nothing against the products that have one (#6757): it
  is listed on the member and decides only when nothing else does (``defers``). Unless a hop proved its installed
  version affected (:data:`_AFFECTED_VERSION`): the member is then never on the fix, and the row names the product.
- A hop on a longer product name than its reference (``Edge Game Assist`` for ``Edge``) proved nothing on it unless a
  source names that product (#7547): the gate no longer verifies one, and a stored one reads the same way. The label
  is a product with no fix of the case (:attr:`GateProducts.others`): listed, it never decides beside another.
- A hop whose reference is an operating system proved that system, whatever installed product it cites: a device's
  OS build is no version of an application whose name holds the word (:func:`_proved`).
- A member a kept hop cites, on which nothing is found, is a disagreement between the two reads: it is
  ``not_comparable`` too, unless a software reading of the asset newer than the decision no longer lists the
  product. It is then gone.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.organization_asset import OrganizationAsset
from app.services.ctem.assets import case_flaw, primary_assets, product_keys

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

#: How a package manager writes the version of what it packages: an epoch, a package revision (``-427.85.1``, ``-r2``),
#: a tag with a release and a revision (``+deb12u1``, ``.el9_4``) or a word joined to the version with a revision of its
#: own (``0.6.1ubuntu0.1``). A tag with one number is the product's as often (``12.8.1.jre8``, ``9.0.sp2``).
_PRE_RELEASE = "alpha|beta|dev|pre|rc"
_PACKAGE_BUILD = re.compile(
    rf"^\d+:|-r?\d|[.+~](?!{_PRE_RELEASE})[a-z]{{2,}}\d+[u_]\d|\d(?!{_PRE_RELEASE})[a-z]{{4,}}\d+\.\d+$"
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
    #: The labels that are another product than the one a hop compared them with, and that no source names (#7547).
    others: frozenset[str] = frozenset()
    #: The products the signals name, their CVEs' included.
    named: tuple[str, ...] = ()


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
    label = str(hop.get("software") or "").strip()
    system = primary_assets.software_family(str(hop.get("reference") or ""))
    if (
        label
        and product_keys.os_family_of(system)
        and not product_keys.os_family_of(primary_assets.software_family(label))
    ):
        return system
    return label


def _software_refs(decision: Mapping[str, Any]) -> list[str]:
    """The software a decision was taken on: what its signal and the CVE's record name."""
    reconcile = decision.get("reconcile")
    refs = reconcile.get("software_refs") if isinstance(reconcile, Mapping) else None
    return [str(ref) for ref in refs if ref] if isinstance(refs, list) else []


def verified_products(decisions: Iterable[Any]) -> GateProducts:
    """The products and assets the version-verified hops of *decisions* name (pure)."""
    decisions = [d for d in decisions if isinstance(d, Mapping)]
    named = tuple(dict.fromkeys(ref for decision in decisions for ref in _software_refs(decision)))
    sources = primary_assets.NamedProducts(named)
    others: set[str] = set()
    own: set[str] = set()
    affected: set[str] = set()
    labels: dict[str, bool] = {}
    cited: dict[str, dict[str, datetime | None]] = {}
    for decision in decisions:
        at = _aware(decision.get("decided_at"))
        for hop in _hops(decision):
            if hop.get("version_verified") is not True or not (label := _proved(hop)):
                continue
            labels.setdefault(label, False)
            if primary_assets.another_product(str(hop.get("reference") or ""), label) and label not in sources:
                others.add(label)
            else:
                own.add(label)
                if hop.get("version_basis") in _AFFECTED_VERSION:
                    affected.add(label)
                labels[label] = labels[label] or hop.get("version_basis") == _BELOW_FIX
            if asset := _key(hop.get("asset")):
                held = cited.setdefault(asset, {})
                known = held.get(label)
                held[label] = max(known, at) if known and at else at or known
    return GateProducts(labels, cited, frozenset(affected), frozenset(others - own), named)


async def of_case(db: AsyncSession, case: Any) -> GateProducts:
    """:func:`verified_products` over the signals of *case* (one read). Raises when they cannot be read."""
    from app.models.ctem_signal import CtemSignal

    async with db.begin_nested():
        found = await db.execute(select(CtemSignal.decision).where(CtemSignal.case_id == case.id))
        return verified_products([decision for (decision,) in found.all()])


def is_distribution_build(version: Any) -> bool:
    """Whether *version* is a distribution's own package build, by how it is written (pure)."""
    return _PACKAGE_BUILD.search(str(version or "").strip().lower()) is not None


def is_another_product(label: str, products: Iterable[str], named: Iterable[str]) -> bool:
    """Whether *label* is a longer name of one of *products* that none of them nor of *named* gives whole (#7547, pure)."""
    products = list(products)
    return any(primary_assets.another_product(product, label) for product in products) and (
        label not in primary_assets.NamedProducts([*products, *named])
    )


def fix_of(
    label: str, below_fix: bool, products: Iterable[tuple[str, str | list[str]]], *, named: Iterable[str] = ()
) -> str | list[str] | None:
    """The fix of the case that applies to a product the gate names *label*, ``None`` when none is known to (pure).

    The one product of the fix map that names it; else the case's only fix, when the gate verified *label*
    against the CVE's fix (*below_fix*). None applies to a longer name that is another product, unless the sources
    name it (*named*, #7547); the fix of that very product comes before the one of a shorter name.
    """
    pairs = list(products)
    if is_another_product(label, [product for product, _fixed in pairs], named):
        return None
    carried = [(product, fixed) for product, fixed in pairs if primary_assets.names_product(product, label)]
    whole = [fixed for product, fixed in carried if not primary_assets.another_product(product, label)]
    if len(whole) == 1 or len(carried) == 1:
        return whole[0] if len(whole) == 1 else carried[0][1]
    return pairs[0][1] if below_fix and len(pairs) == 1 else None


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

    ids = [uuid.UUID(str(a)) for a in asset_ids]
    rows = await db.execute(
        select(Record.asset_id, Record.fields, Record.category).where(
            Record.organization_id == organization_id, Record.asset_id.in_(ids)
        )
    )
    out: dict[str, set[str]] = {}
    for asset_id, fields, category in rows.all():
        out.setdefault(str(asset_id), set()).update(
            primary_assets._record_products(dict(fields or {}), category=category)
        )
    return out


async def _asset_names(db: AsyncSession, organization_id: uuid.UUID, asset_ids: Iterable[str]) -> dict[str, str]:
    asset = OrganizationAsset
    wanted = [uuid.UUID(a) for a in asset_ids]
    found = await db.execute(
        select(asset.id, asset.name).where(asset.organization_id == organization_id, asset.id.in_(wanted))
    )
    return {str(asset_id): str(name or "") for asset_id, name in found.all()}


def as_answer(states: Mapping[str, State]) -> dict[str, Any]:
    """*states* as one product's ``running_versions`` answer read ``with_devices`` (pure)."""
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
                "asset_ids": sorted(row["ids"])[: case_flaw.MAX_ROW_ASSET_IDS],
                "more_asset_ids": max(0, len(row["ids"]) - case_flaw.MAX_ROW_ASSET_IDS),
                "sources": sorted(row["sources"]),
                "status": status,
                **({"status_reason": row["reason"]} if row["reason"] else {}),
            }
            for (version, platform, status), row in rows.items()
        ],
    }
