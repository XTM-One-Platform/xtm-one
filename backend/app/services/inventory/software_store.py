# SPDX-License-Identifier: Apache-2.0

"""Software as an entity of the canonical asset store (#1495): sync and read.

The asset store (``organization_asset_store``) rebuilds the installations of an
organization (``organization_asset_software``: a vendor, product and version on
an asset) from its sources on every profile save, SBOM import or endpoint read.
This module keeps, across those rebuilds, what they install:

- :func:`sync_software` runs at the end of every rebuild: one software per
  vendor, product and language ecosystem (``organization_software``, its id
  stable; ``tar`` on npm and on cargo are two software, #3910), one version per
  software and version (``organization_software_versions``, ``unknown`` when no
  source knows it), each installation linked to its version, and the
  dependencies the SBOMs give (``organization_software_dependencies``:
  ``depends_on`` and ``bundled_in``). A synced software nothing installs any
  more is removed; a software an administrator typed (``origin`` ``manual``)
  stays with its versions.
- :func:`software_rows` is the pure half of the sync (testable without a database).
- :func:`list_software`, :func:`get_software` and :func:`assets_of_version` are
  the paginated reads of the API (``GET /api/v1/inventory/software``);
  :func:`software_csv` its CSV export.
- :func:`create_software`, :func:`update_software`, :func:`delete_software`,
  :func:`attach_software` and :func:`detach_software` are an administrator's
  writes. A synced software is read-only but for its CPE override; a hand-typed
  one is attached to an asset through a hand document anchored on the asset's
  first source record (``organization_asset_sboms`` format ``manual``), so the
  attachment follows the asset through every rebuild and merge.

The CPE of a software is resolved, never guessed (``identity.resolve_cpe``): the
administrator's override, else one a source reported, else ``unresolved``.
Design: ``dev-docs/asset-model.md`` sections 6 and 9.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
import uuid
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from sqlalchemy import and_, case, delete, distinct, func, or_, select, true, tuple_, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.organization_asset import (
    OrganizationAsset,
    OrganizationAssetSoftware,
    OrganizationSoftware,
    OrganizationSoftwareDependency,
    OrganizationSoftwareVersion,
)
from app.services import software_names
from app.services.ctem.assets import product_identity as identity_match
from app.services.ctem.assets.inventory_rows import PUBLISHER_SUFFIXES, publisher_key
from app.services.inventory import asset_identity as identity
from app.services.inventory import systems
from app.services.inventory.asset_platforms import asset_platforms

logger = logging.getLogger(__name__)

#: What a software is (STIX 2.1 Software SCO plus the XTM Platform's SaaS).
SOFTWARE_TYPES: tuple[str, ...] = (
    "application",
    "operating_system",
    "library",
    "firmware",
    "container_image",
    "saas",
)
#: ``synced``: a source reports it (read-only to people); ``manual``: typed by an administrator.
ORIGINS: tuple[str, ...] = ("synced", "manual")
DEPENDS_ON = "depends_on"
BUNDLED_IN = "bundled_in"
DEPENDENCY_KINDS: tuple[str, ...] = (DEPENDS_ON, BUNDLED_IN)
#: The most rows a page answers; a larger ``limit`` is clamped.
MAX_PAGE = 200
#: The most versions one walk of the dependency graph visits (a cycle or a huge graph stops there).
MAX_WALK = 5_000

#: A product key: case-folded vendor and product (what the matcher and the profile read).
Key = tuple[str, str]
#: A software key (#3910): case-folded vendor and product, and the language ecosystem of its purl
#: (``npm``, ``cargo``...; empty for an application, an OS package or a software with no purl), so
#: ``tar`` on npm and ``tar`` on cargo are two software, never one record mixing their versions.
SoftwareKey = tuple[str, str, str]
#: An installed version: case-folded vendor, product and the version as stored.
VersionKey = tuple[str, str, str]
#: An installed version of one software (#3910): case-folded vendor, product, ecosystem and the version.
EcosystemVersionKey = tuple[str, str, str, str]


def purl_ecosystem(purl: Any) -> str:
    """The language ecosystem a purl names (``product_identity.ECOSYSTEM_TARGETS``), else empty (#3910)."""
    return identity_match.ecosystem(str(purl or "").strip()) or ""


def _key(value: Any) -> str:
    return " ".join(str(value or "").split()).casefold()


#: The separators a software search folds to one space (#5408): a source writes ``.net_framework``
#: (Microsoft Defender) where a person types ``.NET Framework``. The SQL form is :data:`_SQL_SEPARATORS`.
_SEPARATORS = re.compile(r"[\s_./-]+")
_SQL_SEPARATORS = "[[:space:]_./-]+"


def search_key(value: Any) -> str:
    """The search form of a name (#5408): case-folded, ``_ - . /`` and whitespace runs as one space, trimmed.

    ``.net_framework``, ``.NET Framework`` and ``net-framework`` all read ``net framework``. The stored
    keys keep the source's spelling; a search compares this form of both sides (:func:`search_column`).
    """
    return _SEPARATORS.sub(" ", str(value or "").casefold()).strip()


def search_column(column: Any) -> Any:
    """*column* (a stored, case-folded key) in :func:`search_key` form, computed in SQL so no row is rewritten."""
    return func.btrim(func.regexp_replace(column, _SQL_SEPARATORS, " ", "g"))


def _like_escape(text: str) -> str:
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def search_terms(q: str) -> list[str]:
    """The terms of a software search (#5408): each word the person typed, in :func:`search_key` form.

    A term is split on whitespace only, so ``a_c`` stays the one term ``a c`` (never ``a`` and ``c``
    apart), while ``microsoft .NET Framework`` is ``microsoft``, ``net`` and ``framework``.
    """
    return [t for t in (search_key(word) for word in str(q or "").split()) if t]


def search_match(q: str, columns: Sequence[Any]) -> Any:
    """Every term of *q* contained in one of *columns* (any column per term), escaped, separators folded (#5408)."""
    folded = [search_column(c) for c in columns]
    return and_(
        *(or_(*(c.like(f"%{_like_escape(term)}%", escape="\\") for c in folded)) for term in search_terms(q)),
        true(),
    )


def _cut(value: Any, size: int) -> str:
    return str(value or "").strip()[:size]


def _limit(limit: int) -> int:
    return max(1, min(int(limit or 50), MAX_PAGE))


def product_cpe(cpe: str) -> str:
    """The product-level form of a CPE 2.3 (version ``*``); a value that is not CPE 2.3 is answered as is."""
    parts = cpe.split(":")
    if len(parts) >= 6 and parts[0] == "cpe" and parts[1] == "2.3":
        parts[5] = "*"
        return ":".join(parts)
    return cpe


def version_cpe(cpe: str, version: str) -> str:
    """*cpe* with *version* set, when the CPE is 2.3 and the version known; else empty."""
    parts = cpe.split(":")
    if len(parts) >= 6 and parts[0] == "cpe" and parts[1] == "2.3" and version and version != identity.UNKNOWN_VERSION:
        parts[5] = version
        return ":".join(parts)
    return ""


def product_purl(purl: str) -> str:
    """A Package URL without its ``@version`` (the software's, not one version's)."""
    head, _, _ = purl.partition("?")
    base, at, _ = head.rpartition("@")
    return base if at and "/" in base else head


def display_name(vendor: str, product: str) -> str:
    """``vendor product`` unless the product already starts with the vendor (``Microsoft Teams``).

    The vendor is also read without its company form (#4119): ``Google LLC`` and ``Google Chrome``
    read ``Google Chrome``, never ``Google LLC Google Chrome``. A localised publisher that ends with
    the product (#4148: ``Auteurs de Brave`` and ``Brave``) reads the product alone.
    """
    vendor, product = vendor.strip(), product.strip()
    publisher = publisher_key(vendor)
    folded = _key(product)
    if (
        not vendor
        or folded.startswith(_key(vendor))
        or folded == publisher
        or folded.startswith(publisher + " ")
        or (folded and publisher.endswith(" " + folded))
    ):
        return product
    return f"{vendor} {product}"


@dataclass
class SoftwareRow:
    """What the sync writes for one software (pure half of :func:`sync_software`)."""

    vendor: str
    product: str
    #: The language ecosystem of its purls (#3910); empty for software that is not a language package.
    ecosystem: str = ""
    sources: set[str] = field(default_factory=set)
    reported_cpes: set[str] = field(default_factory=set)
    purl: str = ""
    first_seen: datetime | None = None
    last_seen: datetime | None = None
    #: version -> {cpe, purl, first_seen, last_seen}
    versions: dict[str, dict[str, Any]] = field(default_factory=dict)
    #: The raw keys (each source's vendor, product, ecosystem) this software gathers (#4119).
    raw_keys: set[SoftwareKey] = field(default_factory=set)


def _earliest(a: datetime | None, b: datetime | None) -> datetime | None:
    return b if a is None else a if b is None else min(a, b)


def _latest(a: datetime | None, b: datetime | None) -> datetime | None:
    return b if a is None else a if b is None else max(a, b)


def raw_key(vendor: Any, product: Any, purl: Any = "") -> SoftwareKey:
    """The key one source writes: its case-folded vendor and product and the ecosystem of its purl."""
    return (_key(vendor), _key(product), purl_ecosystem(purl))


def fold_software_keys(keys: Iterable[SoftwareKey]) -> dict[SoftwareKey, SoftwareKey]:
    """The software each raw key belongs to, publishers folded (#4119; pure, testable).

    Two sources rarely spell a publisher alike (``Google``, ``Google LLC``, ``Google, LLC``):
    the vendor is folded with ``inventory_rows.publisher_key``, the rule the CTEM reads
    (``find_assets_running``) already apply. A key with no vendor joins the one software of
    the same product and ecosystem whose vendor is known; with no such software, or several
    publishers, it stays its own. Two publishers sharing a product name stay two software.
    """
    out: dict[SoftwareKey, SoftwareKey] = {}
    vendors: dict[tuple[str, str], set[str]] = {}
    for vendor, product, ecosystem in set(keys):
        folded = publisher_key(vendor)
        out[(vendor, product, ecosystem)] = (folded, product, ecosystem)
        if folded:
            vendors.setdefault((product, ecosystem), set()).add(folded)
    for raw, (folded, product, ecosystem) in out.items():
        known = vendors.get((product, ecosystem), set())
        if not folded and len(known) == 1:
            out[raw] = (next(iter(known)), product, ecosystem)
    return out


def software_rows(
    installations: Iterable[Mapping[str, Any]], known_keys: Iterable[SoftwareKey] = ()
) -> dict[SoftwareKey, SoftwareRow]:
    """The software and versions *installations* install (pure, testable).

    Each installation holds ``vendor``, ``product``, ``version``, ``cpe``,
    ``purl``, ``sources``, ``first_seen`` and ``last_seen``. The cased spelling
    of a vendor or product wins; a CPE a source reported is kept per version and
    as a candidate for the software's product-level CPE. A language package is
    keyed by its ecosystem too (#3910): same-name packages of two ecosystems are
    two software, each with its own versions and purl. The publisher is folded
    (#4119, :func:`fold_software_keys`, over the installations and *known_keys*,
    the stored records): ``Google LLC`` and an empty vendor of ``Google Chrome``
    are one software, each row listing the raw keys it gathers in ``raw_keys``.
    """
    items = [inst for inst in installations if str(inst.get("product") or "").strip()]
    alias = fold_software_keys(
        [*(raw_key(i.get("vendor"), i.get("product"), i.get("purl")) for i in items), *known_keys]
    )
    out: dict[SoftwareKey, SoftwareRow] = {}
    for inst in items:
        product = str(inst.get("product") or "").strip()
        vendor = str(inst.get("vendor") or "").strip()
        ecosystem = purl_ecosystem(inst.get("purl"))
        raw = (_key(vendor), _key(product), ecosystem)
        key = alias[raw]
        row = out.get(key)
        if row is None:
            row = out[key] = SoftwareRow(vendor=vendor, product=product, ecosystem=ecosystem)
        row.raw_keys.add(raw)
        row.vendor = identity._spelling(row.vendor, vendor)
        row.product = identity._spelling(row.product, product)
        row.sources.update(str(s) for s in inst.get("sources") or [] if s)
        cpe = str(inst.get("cpe") or "").strip()
        purl = str(inst.get("purl") or "").strip()
        if cpe:
            row.reported_cpes.add(product_cpe(cpe))
        if purl and not row.purl:
            row.purl = product_purl(purl)
        first, last = inst.get("first_seen"), inst.get("last_seen")
        row.first_seen = _earliest(row.first_seen, first)
        row.last_seen = _latest(row.last_seen, last)
        version = str(inst.get("version") or "").strip() or identity.UNKNOWN_VERSION
        entry = row.versions.setdefault(version, {"cpe": "", "purl": "", "first_seen": None, "last_seen": None})
        if cpe and not entry["cpe"]:
            entry["cpe"] = cpe
        if purl and not entry["purl"]:
            entry["purl"] = purl
        entry["first_seen"] = _earliest(entry["first_seen"], first)
        entry["last_seen"] = _latest(entry["last_seen"], last)
    return out


def _version_key(soft: Mapping[str, Any], product: str, version: str) -> EcosystemVersionKey:
    return (_key(soft.get("vendor")), _key(product), purl_ecosystem(soft.get("purl")), version)


def dependency_edges(
    software: Sequence[Mapping[str, Any]],
) -> list[tuple[EcosystemVersionKey, EcosystemVersionKey, str]]:
    """The edges the software of ONE asset gives: ``(version, target version, kind)`` (pure, testable).

    ``bundled_in`` and ``depends_on`` name their targets by ``product version``
    (or ``product`` alone when the version is unknown), the labels the SBOM
    parser writes; a label resolves only to software of the same asset, and a
    label that names nothing there is dropped. A version is keyed with its
    ecosystem (#3910), so an edge lands on the package of the purl it names.
    """
    labels: dict[str, EcosystemVersionKey] = {}
    for soft in software:
        product = str(soft.get("product") or "").strip()
        if not product:
            continue
        version = str(soft.get("version") or "").strip() or identity.UNKNOWN_VERSION
        vkey = _version_key(soft, product, version)
        labels.setdefault(_key(f"{product} {version}"), vkey)
        if version == identity.UNKNOWN_VERSION:
            labels.setdefault(_key(product), vkey)
    edges: list[tuple[EcosystemVersionKey, EcosystemVersionKey, str]] = []
    for soft in software:
        product = str(soft.get("product") or "").strip()
        if not product:
            continue
        version = str(soft.get("version") or "").strip() or identity.UNKNOWN_VERSION
        source = _version_key(soft, product, version)
        targets = [(label, DEPENDS_ON) for label in soft.get("depends_on") or []]
        if soft.get("bundled_in"):
            targets.append((soft["bundled_in"], BUNDLED_IN))
        for label, kind in targets:
            target = labels.get(_key(label))
            if target is not None and target != source and (source, target, kind) not in edges:
                edges.append((source, target, kind))
    return edges


def software_types(software: Iterable[Mapping[str, Any]]) -> dict[SoftwareKey, str]:
    """The type the sources declare for each software (pure, testable).

    An SBOM component says what it is (``library``, ``operating_system``, ...);
    a type other than ``application`` wins, a value outside :data:`SOFTWARE_TYPES`
    is ignored. A software no source types is absent (the sync reads :func:`undeclared_type`).
    """
    out: dict[SoftwareKey, str] = {}
    for soft in software:
        product = str(soft.get("product") or "").strip()
        declared = str(soft.get("type") or "").strip()
        if not product or declared not in SOFTWARE_TYPES:
            continue
        key = (_key(soft.get("vendor")), _key(product), purl_ecosystem(soft.get("purl")))
        if out.get(key, "application") == "application":
            out[key] = declared
    return out


def undeclared_type(vendor: str, product: str, ecosystem: str = "") -> str:
    """The type of a software no source types (pure, #7559): ``operating_system`` when its name is one's.

    Microsoft Defender lists ``windows_11`` beside the programs of a device and types neither. The name is
    read by :mod:`systems`, behind its own publisher only, and never for a language package: the cargo crate
    ``windows`` is a library (#6011).
    """
    if ecosystem:
        return "application"
    publisher = publisher_key(vendor)
    said = systems.named(product) or systems.named(f"{publisher} {product}" if publisher else None)
    return "operating_system" if said and systems.published_by(said.family, publisher) else "application"


async def has_legacy_package_record(db: AsyncSession, organization_id: uuid.UUID) -> bool:
    """Whether a synced software of *organization_id* is a language package stored with no ecosystem (#3910).

    A record written before the ecosystem was a key carries its first purl (``pkg:npm/tar``) and an
    empty ecosystem; the asset store rebuilds once when one is left, which splits it. One bounded probe.
    """
    soft = OrganizationSoftware
    purl = func.lower(soft.purl)
    found = await db.execute(
        select(soft.id)
        .where(
            soft.organization_id == organization_id,
            soft.origin == "synced",
            soft.ecosystem == "",
            or_(*(purl.like(f"pkg:{kind}/%") for kind in sorted(identity_match.ECOSYSTEM_TARGETS))),
        )
        .limit(1)
    )
    return found.first() is not None


def _adopt_legacy_records(
    stored: dict[SoftwareKey, OrganizationSoftware], rows: Mapping[SoftwareKey, SoftwareRow]
) -> None:
    """Give a synced record with no ecosystem that the sources now key by ecosystem to one of them (#3910).

    A record written before the ecosystem was a key (``tar`` mixing npm and cargo) keeps its id,
    type and CPE override: it becomes the record of the ecosystem of its own purl when the sources
    still report it, else the first one in order. The other ecosystems get records of their own.
    A hand-typed record never moves.
    """
    for key, soft in list(stored.items()):
        vendor_key, product_key, ecosystem = key
        if ecosystem or soft.origin == "manual" or key in rows:
            continue
        free = sorted(k for k in rows if k[0] == vendor_key and k[1] == product_key and k[2] and k not in stored)
        if not free:
            continue
        own = (vendor_key, product_key, purl_ecosystem(soft.purl))
        target = own if own in free else free[0]
        soft.ecosystem = target[2]
        del stored[key]
        stored[target] = soft


def fold_stored_records(
    records: Iterable[OrganizationSoftware], alias: Mapping[SoftwareKey, SoftwareKey]
) -> tuple[dict[SoftwareKey, OrganizationSoftware], list[tuple[OrganizationSoftware, OrganizationSoftware]]]:
    """The stored records by folded key, and the synced twins to merge into a kept record (#4119; pure).

    *alias* maps each raw key the installations write to its folded key (:func:`software_rows`);
    a stored key the installations no longer write folds its publisher alone. Of the records one
    key gathers, a hand-typed one is kept first, then the one already keyed by the folded
    publisher, then one with a vendor, then the oldest: its id, type and CPE override stay. The
    other synced records are answered as ``(twin, kept)``, to delete: their versions go with them
    and the sync relinks every installation to the kept record. A kept record with no CPE override
    takes the first one a merged twin carries, so an administrator's override is never lost by
    the merge. A second hand-typed record is never merged: it stays as it is, outside the answer.
    """
    groups: dict[SoftwareKey, list[OrganizationSoftware]] = {}
    for soft in records:
        raw = (soft.vendor_key, soft.product_key, soft.ecosystem or "")
        key = alias.get(raw)
        if key is None and soft.origin != "manual":
            # A record stored with a certificate subject and a package identity (#4148), or with
            # its version in the name (``Ollama version 0.40.21``, #5870), joins the record of the
            # name the installations now write.
            named = software_names.normalize_software(soft.vendor, soft.product)
            if named["raw_vendor"] or named["raw_product"]:
                renamed = (_key(named["vendor"]), _key(named["product"]), raw[2])
                key = alias.get(renamed) or (publisher_key(renamed[0]), renamed[1], renamed[2])
        if key is None:
            key = (publisher_key(raw[0]), raw[1], raw[2])
        groups.setdefault(key, []).append(soft)
    stored: dict[SoftwareKey, OrganizationSoftware] = {}
    twins: list[tuple[OrganizationSoftware, OrganizationSoftware]] = []
    for key, group in groups.items():
        group.sort(
            key=lambda s: (
                s.origin != "manual",
                s.product_key != key[1],
                s.vendor_key != key[0],
                not s.vendor_key,
                getattr(s, "created_at", None) is None,
                getattr(s, "created_at", None) or datetime.min,
                str(s.id),
            )
        )
        kept = stored[key] = group[0]
        merged = [twin for twin in group[1:] if twin.origin != "manual"]
        if not getattr(kept, "cpe_override", None):
            override = next((t.cpe_override for t in merged if getattr(t, "cpe_override", None)), None)
            if override:
                kept.cpe_override = override
        twins.extend((twin, kept) for twin in merged)
    return stored, twins


async def has_unfolded_publisher_record(db: AsyncSession, organization_id: uuid.UUID) -> bool:
    """Whether a synced software of *organization_id* was stored before publishers were folded (#4119).

    Such a record carries a company form or a comma in its vendor key (``google llc``), or has no
    vendor while exactly one other record of the same product and ecosystem has one. The asset
    store rebuilds once when one is left, which merges the twins. Two bounded probes.
    """
    soft = OrganizationSoftware
    suffixes = "|".join(sorted(re.escape(s) for s in PUBLISHER_SUFFIXES))
    company_form = await db.execute(
        select(soft.id)
        .where(
            soft.organization_id == organization_id,
            soft.origin == "synced",
            or_(soft.vendor_key.contains(","), soft.vendor_key.regexp_match(f" ({suffixes})$")),
        )
        .limit(1)
    )
    if company_form.first() is not None:
        return True
    vendorless = await db.execute(
        select(soft.product_key)
        .where(soft.organization_id == organization_id)
        .group_by(soft.product_key, soft.ecosystem)
        .having(
            func.count(distinct(soft.vendor_key)).filter(soft.vendor_key != "") == 1,
            func.bool_or(and_(soft.vendor_key == "", soft.origin == "synced")),
        )
        .limit(1)
    )
    return vendorless.first() is not None


#: A product key that ends with ``version <x.y.z>`` (``ollama version 0.40.21``, #5870), as PostgreSQL reads it.
_VERSION_SUFFIX_SQL = r"\S[ -]+(version|ver\.?) +v?[0-9]+(\.[0-9]+){1,3}$"


async def has_version_suffix_record(db: AsyncSession, organization_id: uuid.UUID) -> bool:
    """Whether an installation or synced software of *organization_id* has its version in its product (#5870).

    Intune reports some Windows apps as ``<Product> version <x.y.z>``; a store built before that
    suffix was dropped holds one record per version. One rebuild renames the installations and
    merges those records into the product's. Two bounded probes.
    """
    install = await db.execute(
        select(OrganizationAssetSoftware.id)
        .where(
            OrganizationAssetSoftware.organization_id == organization_id,
            OrganizationAssetSoftware.product_key.regexp_match(_VERSION_SUFFIX_SQL),
        )
        .limit(1)
    )
    if install.first() is not None:
        return True
    soft = OrganizationSoftware
    record = await db.execute(
        select(soft.id)
        .where(
            soft.organization_id == organization_id,
            soft.origin == "synced",
            soft.product_key.regexp_match(_VERSION_SUFFIX_SQL),
        )
        .limit(1)
    )
    return record.first() is not None


#: A vendor key that is a certificate subject (``cn=microsoft corporation, o=...``), as PostgreSQL reads it.
_CERTIFICATE_VENDOR_SQL = r"^\s*(cn|o|ou)\s*="


async def has_certificate_publisher_record(db: AsyncSession, organization_id: uuid.UUID) -> bool:
    """Whether an installation or synced software of *organization_id* has a certificate subject as vendor (#4148).

    Intune reports a Store app's publisher as its signing certificate subject; a store built before
    those were read as publishers rebuilds once, which renames the installations and merges the
    records into the readable ones. Two bounded probes.
    """
    install = await db.execute(
        select(OrganizationAssetSoftware.id)
        .where(
            OrganizationAssetSoftware.organization_id == organization_id,
            OrganizationAssetSoftware.vendor_key.regexp_match(_CERTIFICATE_VENDOR_SQL),
        )
        .limit(1)
    )
    if install.first() is not None:
        return True
    soft = OrganizationSoftware
    record = await db.execute(
        select(soft.id)
        .where(
            soft.organization_id == organization_id,
            soft.origin == "synced",
            soft.vendor_key.regexp_match(_CERTIFICATE_VENDOR_SQL),
        )
        .limit(1)
    )
    return record.first() is not None


#: Installation links written per bulk UPDATE statement by :func:`sync_software` (#4191 S4).
LINK_CHUNK = 2000


async def sync_software(
    db: AsyncSession,
    organization_id: uuid.UUID,
    edges: Iterable[tuple[EcosystemVersionKey, EcosystemVersionKey, str]] = (),
    types: Mapping[SoftwareKey, str] | None = None,
) -> dict[str, int]:
    """Bring the software, versions and dependencies of *organization_id* in line with its installations.

    *types* (:func:`software_types`) gives a synced software the type its sources declare, a software
    none of them types being read by its name (:func:`undeclared_type`, #7559);
    a hand-typed software keeps the type its administrator chose.

    A software is keyed by publisher, product and ecosystem (#3910, #4119): sources that spell
    one publisher differently, or give none, sync into one record (:func:`fold_software_keys`);
    synced twins stored before the fold are merged into one record (:func:`fold_stored_records`),
    the merged ids logged. A synced record stored before
    the ecosystem was a key (one record mixing ``tar`` of npm and of cargo) is split here: the
    ecosystem it should carry keeps its id, the others get records of their own, and every
    installation is relinked to the version of its own purl, so none is lost.

    Runs after a rebuild wrote the installations (the caller commits). Answers
    counts: ``software``, ``versions``, ``dependencies`` written and ``removed``.
    """
    invalidate_for_write(db, organization_id)
    # Plain rows, never ORM objects (#4191 S4): one object per installation, then one dirty attribute each,
    # held the event loop through the flush hooks (~0.8 s on 24,000 installations). Links are written below
    # with one bulk UPDATE of the rows that change.
    installs = (
        await db.execute(
            select(
                OrganizationAssetSoftware.id,
                OrganizationAssetSoftware.vendor,
                OrganizationAssetSoftware.product,
                OrganizationAssetSoftware.vendor_key,
                OrganizationAssetSoftware.product_key,
                OrganizationAssetSoftware.version,
                OrganizationAssetSoftware.cpe,
                OrganizationAssetSoftware.purl,
                OrganizationAssetSoftware.sources,
                OrganizationAssetSoftware.first_seen_at,
                OrganizationAssetSoftware.last_seen_at,
                OrganizationAssetSoftware.software_version_id,
            ).where(OrganizationAssetSoftware.organization_id == organization_id)
        )
    ).all()
    records = list(
        (await db.execute(select(OrganizationSoftware).where(OrganizationSoftware.organization_id == organization_id)))
        .scalars()
        .all()
    )
    manual_keys = [(s.vendor_key, s.product_key, s.ecosystem or "") for s in records if s.origin == "manual"]
    rows = software_rows(
        (
            {
                "vendor": i.vendor,
                "product": i.product,
                "version": i.version,
                "cpe": i.cpe,
                "purl": i.purl,
                "sources": i.sources,
                "first_seen": i.first_seen_at,
                "last_seen": i.last_seen_at,
            }
            for i in installs
        ),
        known_keys=manual_keys,
    )
    # The folded key of every raw key the installations and the hand-typed records write (#4119).
    alias = fold_software_keys([*(raw for row in rows.values() for raw in row.raw_keys), *manual_keys])
    stored, twins = fold_stored_records(records, alias)
    for twin, _kept in twins:
        await db.delete(twin)
    if twins:
        # The merge log (#4119): which synced twin went into which record, so a merge can be traced.
        logger.info(
            "organization %s: %d software twin(s) merged: %s",
            organization_id,
            len(twins),
            ", ".join(f"{twin.id}->{keeper.id}" for twin, keeper in twins),
        )
        await db.flush()
    for key, soft in stored.items():
        if soft.origin != "manual" and soft.vendor_key != key[0][:200]:
            soft.vendor_key = key[0][:200]
        if soft.origin != "manual" and soft.product_key != key[1][:200]:
            soft.product_key = key[1][:200]
    _adopt_legacy_records(stored, rows)
    folded_types: dict[SoftwareKey, str] = {}
    for raw, declared in (types or {}).items():
        key = alias.get(raw, raw)
        if folded_types.get(key, "application") == "application":
            folded_types[key] = declared
    removed = 0
    for key, soft in list(stored.items()):
        if key not in rows and soft.origin != "manual":
            await db.delete(soft)
            del stored[key]
            removed += 1
    for key, row in rows.items():
        existing = stored.get(key)
        if existing is not None:
            soft = existing
        else:
            soft = OrganizationSoftware(
                id=uuid.uuid4(),
                organization_id=organization_id,
                vendor_key=key[0][:200],
                product_key=key[1][:200],
                ecosystem=key[2],
                origin="synced",
                software_type="application",
            )
            db.add(soft)
            stored[key] = soft
        if soft.origin != "manual":
            soft.software_type = folded_types.get(key) or undeclared_type(row.vendor, row.product, key[2])
        soft.vendor = _cut(row.vendor, 200)
        soft.product = _cut(row.product, 200)
        # The name an administrator gave a hand-typed software stays; a synced one takes the sources'.
        if soft.origin != "manual" or not soft.name:
            soft.name = _cut(display_name(row.vendor, row.product), 300)
        soft.name_key = _key(soft.name)[:300]
        soft.sources = sorted(row.sources | ({"manual"} if soft.origin == "manual" else set()))
        soft.purl = _cut(soft.purl or row.purl, 500) if soft.origin == "manual" else _cut(row.purl, 500)
        soft.first_seen_at = row.first_seen
        soft.last_seen_at = row.last_seen
        resolved = identity.resolve_cpe(
            row.vendor, row.product, "", reported=row.reported_cpes, override=soft.cpe_override or ""
        )
        soft.cpe = _cut(resolved["cpe"], 300)
        soft.cpe_state = resolved["confidence"]
    await db.flush()
    versions = {
        (v.software_id, v.version): v
        for v in (
            await db.execute(
                select(OrganizationSoftwareVersion).where(
                    OrganizationSoftwareVersion.organization_id == organization_id
                )
            )
        )
        .scalars()
        .all()
    }
    wanted: set[tuple[uuid.UUID, str]] = set()
    by_version_key: dict[EcosystemVersionKey, uuid.UUID] = {}
    written = 0
    for key, row in rows.items():
        soft = stored[key]
        for version, entry in row.versions.items():
            vkey = (soft.id, _cut(version, 100))
            wanted.add(vkey)
            ver = versions.get(vkey)
            if ver is None:
                ver = OrganizationSoftwareVersion(
                    id=uuid.uuid4(), organization_id=organization_id, software_id=soft.id, version=vkey[1]
                )
                db.add(ver)
                versions[vkey] = ver
                written += 1
            ver.cpe = _cut(entry["cpe"] or version_cpe(soft.cpe, version), 300)
            ver.purl = _cut(entry["purl"], 500)
            ver.first_seen_at = entry["first_seen"]
            ver.last_seen_at = entry["last_seen"]
            by_version_key[(key[0], key[1], key[2], version)] = ver.id
    # Every hand-typed record keeps its versions, a second one of a folded key included (#4119).
    manual = {s.id for s in records if s.origin == "manual"}
    for vkey, ver in list(versions.items()):
        if vkey not in wanted and ver.software_id not in manual:
            await db.delete(ver)
            removed += 1
    await db.flush()
    links: list[dict[str, Any]] = []
    for inst in installs:
        version = inst.version or identity.UNKNOWN_VERSION
        raw = (inst.vendor_key, inst.product_key, purl_ecosystem(inst.purl))
        linked = by_version_key.get((*alias.get(raw, raw), version))
        if linked != inst.software_version_id:
            links.append({"id": inst.id, "software_version_id": linked})
    for start in range(0, len(links), LINK_CHUNK):
        # ORM bulk UPDATE by primary key: one executemany, no object loaded, no flush hook per row.
        await db.execute(update(OrganizationAssetSoftware), links[start : start + LINK_CHUNK])
    # The edges are rebuilt whole with the installations: an SBOM removed takes its edges with it.
    await db.execute(
        delete(OrganizationSoftwareDependency).where(OrganizationSoftwareDependency.organization_id == organization_id)
    )
    seen: set[tuple[uuid.UUID, uuid.UUID, str]] = set()
    dependencies = 0
    for source, target, kind in edges:
        src = by_version_key.get((*alias.get(source[:3], source[:3]), source[3]))
        dst = by_version_key.get((*alias.get(target[:3], target[:3]), target[3]))
        if src is None or dst is None or src == dst or (src, dst, kind) in seen:
            continue
        seen.add((src, dst, kind))
        db.add(
            OrganizationSoftwareDependency(
                organization_id=organization_id,
                version_id=src,
                depends_on_version_id=dst,
                kind=kind,
                sources=["sbom"],
            )
        )
        dependencies += 1
    await db.flush()
    return {
        "software": len(rows),
        "versions": written,
        "dependencies": dependencies,
        "removed": removed,
        "merged": len(twins),
    }


# ── Reads ─────────────────────────────────────────────────────────────


@dataclass
class Page:
    items: list[dict[str, Any]]
    total: int
    offset: int
    limit: int


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value else None


def _software_dict(
    soft: OrganizationSoftware, *, versions: int = 0, assets: int = 0, unknown: bool = False
) -> dict[str, Any]:
    return {
        "id": str(soft.id),
        "name": soft.name or display_name(soft.vendor, soft.product),
        "vendor": soft.vendor,
        "product": soft.product,
        "type": soft.software_type,
        "description": soft.description or "",
        "cpe": soft.cpe,
        "cpe_state": soft.cpe_state,
        "cpe_override": soft.cpe_override or "",
        "purl": soft.purl,
        "ecosystem": soft.ecosystem or "",
        "origin": soft.origin,
        "editable": soft.origin == "manual",
        "sources": list(soft.sources or []),
        "version_count": versions,
        "asset_count": assets,
        "has_unknown_version": unknown,
        "first_seen": _iso(soft.first_seen_at),
        "last_seen": _iso(soft.last_seen_at),
    }


def _values(value: str | Sequence[str]) -> list[str]:
    """One filter value or several, stripped, the empty ones dropped."""
    items = [value] if isinstance(value, str) else list(value)
    return [v.strip() for v in items if v and v.strip()]


def search_rank(q: str) -> list[Any]:
    """The order of a software search on *q* (#4119): exact, whole word, prefix, contains, then assets.

    An exact product or name (``chrome`` is product ``Chrome``, ``google chrome`` is name
    ``Google Chrome``) ranks first, then a product or name holding the text as a whole word
    (``Google Chrome`` for ``chrome``), then one starting with it (``chromedriver``), then one
    merely containing it (``@types/chrome``, ``com.android.chrome``); within a tier, the software
    on more assets first.
    """
    soft = OrganizationSoftware
    ver = OrganizationSoftwareVersion
    inst = OrganizationAssetSoftware
    # Both sides in search form (#5408): ``.net_framework`` is an exact match of ``.NET Framework``.
    key = search_key(q)
    needle = _like_escape(key)
    columns = (search_column(soft.product_key), search_column(soft.name_key))
    word = (needle + " %", "% " + needle, "% " + needle + " %")
    tier = case(
        (or_(*(c == key for c in columns)), 0),
        (or_(*(c.like(w, escape="\\") for c in columns for w in word)), 1),
        (or_(*(c.like(needle + "%", escape="\\") for c in columns)), 2),
        else_=3,
    )
    assets = (
        select(func.count(distinct(inst.asset_id)))
        .join(ver, ver.id == inst.software_version_id)
        .where(ver.software_id == soft.id)
        .correlate(soft)
        .scalar_subquery()
    )
    return [tier, assets.desc()]


#: The facets of the Software tab's filter panel (#5261), as :func:`list_software` filters them.
FACET_FIELDS: tuple[str, ...] = ("type", "origin", "source", "cpe_state")


def _software_where(
    organization_id: uuid.UUID,
    *,
    q: str = "",
    filters: Mapping[str, str | Sequence[str]] | None = None,
    vendor: str = "",
    unknown_version: bool | None = None,
    skip: str = "",
) -> list[Any]:
    """The clauses of a software list: the search, each picked facet (any of its values) but *skip*."""
    soft = OrganizationSoftware
    ver = OrganizationSoftwareVersion
    picked = {name: _values(value) for name, value in (filters or {}).items() if name != skip}
    where: list[Any] = [soft.organization_id == organization_id]
    if search_terms(q):
        where.append(search_match(q, (soft.name_key, soft.vendor_key, soft.product_key)))
    if types := picked.get("type"):
        where.append(soft.software_type.in_(types))
    if vendor.strip():
        where.append(soft.vendor_key == _key(vendor))
    if origins := picked.get("origin"):
        where.append(soft.origin.in_(origins))
    if states := picked.get("cpe_state"):
        where.append(soft.cpe_state.in_(states))
    if sources := picked.get("source"):
        where.append(or_(*(soft.sources.contains([s]) for s in sources)))
    unknown_ids = select(ver.software_id).where(
        ver.organization_id == organization_id, ver.version == identity.UNKNOWN_VERSION
    )
    if unknown_version is True:
        where.append(soft.id.in_(unknown_ids))
    elif unknown_version is False:
        where.append(soft.id.not_in(unknown_ids))
    return where


async def types_matching(db: AsyncSession, organization_id: uuid.UUID, q: str) -> dict[str, int]:
    """How many software match the search *q* alone, per type: what the filters of an empty list removed (#7559)."""
    soft = OrganizationSoftware
    rows = await db.execute(
        select(soft.software_type, func.count())
        .where(*_software_where(organization_id, q=q))
        .group_by(soft.software_type)
        .order_by(soft.software_type)
    )
    return {str(kind): int(count) for kind, count in rows.all()}


async def software_facets(
    db: AsyncSession,
    organization_id: uuid.UUID,
    *,
    q: str = "",
    filters: Mapping[str, str | Sequence[str]] | None = None,
) -> dict[str, list[dict[str, Any]]]:
    """Each value the Software tab filters on with its software count (#5261), as :func:`asset_facets` does.

    A facet's counts apply the search and every OTHER facet's picked values (OR within a
    facet, AND across), so a count says how many software picking that value would add.
    """
    soft = OrganizationSoftware
    columns = {"type": soft.software_type, "origin": soft.origin, "cpe_state": soft.cpe_state}
    facets: dict[str, list[dict[str, Any]]] = {}
    for name, column in columns.items():
        where = [*_software_where(organization_id, q=q, filters=filters, skip=name), column != ""]
        rows = (
            await db.execute(
                select(column, func.count()).where(*where).group_by(column).order_by(column).limit(MAX_PAGE)
            )
        ).all()
        facets[name] = [{"value": str(value), "count": int(count)} for value, count in rows]
    # A software lists several sources: one row per source it carries, each software counted once per source.
    element = func.jsonb_array_elements_text(soft.sources).table_valued("value").render_derived(name="src")
    rows = (
        await db.execute(
            select(element.c.value, func.count(distinct(soft.id)))
            .select_from(soft)
            .join(element, true())
            .where(*_software_where(organization_id, q=q, filters=filters, skip="source"))
            .group_by(element.c.value)
            .order_by(element.c.value)
            .limit(MAX_PAGE)
        )
    ).all()
    facets["source"] = [{"value": str(value), "count": int(count)} for value, count in rows if value]
    return {name: facets[name] for name in FACET_FIELDS}


async def list_software(
    db: AsyncSession,
    organization_id: uuid.UUID,
    *,
    q: str = "",
    software_type: str | Sequence[str] = "",
    vendor: str = "",
    source: str | Sequence[str] = "",
    origin: str | Sequence[str] = "",
    cpe_state: str | Sequence[str] = "",
    unknown_version: bool | None = None,
    offset: int = 0,
    limit: int = 50,
) -> Page:
    """The software of *organization_id*, by name, with its version and asset counts, filtered and paginated.

    A search *q* is ranked by relevance (:func:`search_rank`, #4119), never alphabetically alone.

    *software_type*, *origin*, *cpe_state* and *source* take one value or several (any of them, the
    Software tab's filter panel, :func:`software_facets`).
    """
    limit, offset = _limit(limit), max(0, int(offset or 0))
    soft = OrganizationSoftware
    ver = OrganizationSoftwareVersion
    inst = OrganizationAssetSoftware
    where = _software_where(
        organization_id,
        q=q,
        filters={"type": software_type, "origin": origin, "cpe_state": cpe_state, "source": source},
        vendor=vendor,
        unknown_version=unknown_version,
    )
    total = (await db.execute(select(func.count()).select_from(soft).where(*where))).scalar() or 0
    order: list[Any] = [soft.name_key, soft.id]
    if search_terms(q):
        order = [*search_rank(q), soft.name_key, soft.id]
    page = (await db.execute(select(soft).where(*where).order_by(*order).offset(offset).limit(limit))).scalars().all()
    ids = [s.id for s in page]
    counts: dict[uuid.UUID, tuple[int, bool]] = {}
    assets: dict[uuid.UUID, int] = {}
    if ids:
        for sid, n, unknown in (
            await db.execute(
                select(
                    ver.software_id,
                    func.count(ver.id),
                    func.bool_or(ver.version == identity.UNKNOWN_VERSION),
                )
                .where(ver.software_id.in_(ids))
                .group_by(ver.software_id)
            )
        ).all():
            counts[sid] = (int(n), bool(unknown))
        for sid, n in (
            await db.execute(
                select(ver.software_id, func.count(func.distinct(inst.asset_id)))
                .join(inst, inst.software_version_id == ver.id)
                .where(ver.software_id.in_(ids))
                .group_by(ver.software_id)
            )
        ).all():
            assets[sid] = int(n)
    items = [
        _software_dict(
            s,
            versions=counts.get(s.id, (0, False))[0],
            assets=assets.get(s.id, 0),
            unknown=counts.get(s.id, (0, False))[1],
        )
        for s in page
    ]
    return Page(items=items, total=int(total), offset=offset, limit=limit)


async def _edges(db: AsyncSession, version_ids: Sequence[uuid.UUID], *, reverse: bool) -> list[dict[str, Any]]:
    """The dependencies of *version_ids* (``reverse``: the versions that depend on them), with the software named."""
    if not version_ids:
        return []
    dep = OrganizationSoftwareDependency
    ver = OrganizationSoftwareVersion
    soft = OrganizationSoftware
    mine, other = (
        (dep.depends_on_version_id, dep.version_id) if reverse else (dep.version_id, dep.depends_on_version_id)
    )
    rows = (
        await db.execute(
            select(dep.kind, dep.scope, mine, ver.id, ver.version, soft.id, soft.name)
            .join(ver, ver.id == other)
            .join(soft, soft.id == ver.software_id)
            .where(mine.in_(version_ids))
            .order_by(soft.name_key, ver.version)
        )
    ).all()
    return [
        {
            "kind": kind,
            "scope": scope,
            "from_version_id": str(own),
            "version_id": str(vid),
            "version": version,
            "software_id": str(sid),
            "software_name": name,
        }
        for kind, scope, own, vid, version, sid, name in rows
    ]


async def get_software(
    db: AsyncSession,
    organization_id: uuid.UUID,
    software_id: uuid.UUID,
    *,
    installations_offset: int = 0,
    installations_limit: int = 100,
    installations_q: str = "",
) -> dict[str, Any] | None:
    """One software: its versions with asset counts, a page of its installations, what it depends on and what uses it.

    *installations_q* narrows the installations page (and its ``total``) to the assets whose name holds it;
    the software's own asset count stays the whole count.
    """
    soft = (
        await db.execute(
            select(OrganizationSoftware).where(
                OrganizationSoftware.organization_id == organization_id, OrganizationSoftware.id == software_id
            )
        )
    ).scalar_one_or_none()
    if soft is None:
        return None
    ver = OrganizationSoftwareVersion
    inst = OrganizationAssetSoftware
    versions = (await db.execute(select(ver).where(ver.software_id == soft.id).order_by(ver.version))).scalars().all()
    ids = [v.id for v in versions]
    per_version = (
        {
            vid: int(n)
            for vid, n in (
                await db.execute(
                    select(inst.software_version_id, func.count(func.distinct(inst.asset_id)))
                    .where(inst.software_version_id.in_(ids))
                    .group_by(inst.software_version_id)
                )
            ).all()
        }
        if ids
        else {}
    )
    limit, offset = _limit(installations_limit), max(0, int(installations_offset or 0))
    where = inst.software_version_id.in_(ids) if ids else inst.id.is_(None)
    page_where = [where]
    if installations_q.strip():
        page_where.append(OrganizationAsset.name_key.like(f"%{_key(installations_q)}%"))
    total = (
        await db.execute(
            select(func.count())
            .select_from(inst)
            .join(OrganizationAsset, OrganizationAsset.id == inst.asset_id)
            .where(*page_where)
        )
    ).scalar() or 0
    rows = (
        await db.execute(
            select(inst, OrganizationAsset.name)
            .join(OrganizationAsset, OrganizationAsset.id == inst.asset_id)
            .where(*page_where)
            .order_by(OrganizationAsset.name_key, inst.version, OrganizationAsset.id)
            .offset(offset)
            .limit(limit)
        )
    ).all()
    asset_count = (await db.execute(select(func.count(func.distinct(inst.asset_id))).where(where))).scalar() or 0
    return {
        **_software_dict(
            soft,
            versions=len(versions),
            assets=int(asset_count),
            unknown=any(v.version == identity.UNKNOWN_VERSION for v in versions),
        ),
        "versions": [
            {
                "id": str(v.id),
                "version": v.version,
                "cpe": v.cpe,
                "purl": v.purl,
                "ecosystem": soft.ecosystem or "",
                "eol": v.eol or None,
                "asset_count": per_version.get(v.id, 0),
                "first_seen": _iso(v.first_seen_at),
                "last_seen": _iso(v.last_seen_at),
            }
            for v in versions
        ],
        "installations": {
            "items": [
                {
                    "asset_id": str(i.asset_id),
                    "asset_name": name,
                    "version_id": str(i.software_version_id) if i.software_version_id else None,
                    "version": i.version,
                    "install_date": i.install_date or None,
                    "bundled_in": i.bundled_in or None,
                    "sources": list(i.sources or []),
                    "first_seen": _iso(i.first_seen_at),
                    "last_seen": _iso(i.last_seen_at),
                }
                for i, name in rows
            ],
            "total": int(total),
            "offset": offset,
            "limit": limit,
        },
        "depends_on": await _edges(db, ids, reverse=False),
        "used_by": await _edges(db, ids, reverse=True),
    }


async def assets_of_version(
    db: AsyncSession,
    organization_id: uuid.UUID,
    version_id: uuid.UUID,
    *,
    through_dependencies: bool = True,
    offset: int = 0,
    limit: int = 50,
) -> Page | None:
    """The assets where a software version is present, directly or (``through_dependencies``) under one that needs it.

    Each item names the asset, the version installed there and ``via``: empty
    when the version itself is installed, else the installed version that
    depends on it (directly or transitively). ``None``: no such version.
    """
    ver = OrganizationSoftwareVersion
    found = (
        await db.execute(select(ver.id).where(ver.organization_id == organization_id, ver.id == version_id))
    ).scalar_one_or_none()
    if found is None:
        return None
    dep = OrganizationSoftwareDependency
    reach: dict[uuid.UUID, uuid.UUID | None] = {version_id: None}
    frontier = [version_id]
    while through_dependencies and frontier and len(reach) < MAX_WALK:
        edges = (
            await db.execute(
                select(dep.version_id, dep.depends_on_version_id).where(dep.depends_on_version_id.in_(frontier))
            )
        ).all()
        frontier = []
        for user, _target in edges:
            if user not in reach:
                reach[user] = user
                frontier.append(user)
    inst = OrganizationAssetSoftware
    limit, offset = _limit(limit), max(0, int(offset or 0))
    where = [inst.organization_id == organization_id, inst.software_version_id.in_(list(reach))]
    total = (await db.execute(select(func.count()).select_from(inst).where(*where))).scalar() or 0
    rows = (
        await db.execute(
            select(inst, OrganizationAsset.name)
            .join(OrganizationAsset, OrganizationAsset.id == inst.asset_id)
            .where(*where)
            .order_by(OrganizationAsset.name_key, inst.product_key, inst.version, OrganizationAsset.id)
            .offset(offset)
            .limit(limit)
        )
    ).all()
    return Page(
        items=[
            {
                "asset_id": str(i.asset_id),
                "asset_name": name,
                "product": i.product,
                "version": i.version,
                "via": None if i.software_version_id == version_id else f"{i.product} {i.version}",
            }
            for i, name in rows
        ],
        total=int(total),
        offset=offset,
        limit=limit,
    )


# ── The matcher's view: what the organization runs (#1495, slice 3) ──────


def matcher_entries(software: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """The products the CVE matcher looks for (pure, testable): one entry per software.

    *software* holds one mapping per software entity (``vendor``, ``product``,
    ``cpe``, ``versions``: the versions installed, ``unknown`` included). The
    entry's ``version`` is the installed version when the organization runs
    exactly one known version of it, else empty (several versions, or only
    ``unknown``: the matcher then states no single installed version, never a
    guess). ``versions`` lists every known installed version (#1783), so the
    matcher checks each of them against OpenCTI's Software of that version.
    The Software entities are the one store of the organization's software
    (#5261: the rows typed before #1495 were moved into it by ``s5261soft01``).
    Each entry carries ``product``, ``vendor``, ``cpe``, ``version``,
    ``versions``, ``label`` (the name the case and the why line show) and
    ``version_source`` (``software``: where its versions were read, #2038).
    """
    out: list[dict[str, Any]] = []
    seen: dict[Key, dict[str, Any]] = {}
    # The keys of *seen* by product: a vendor-less software finds its namesake in one lookup, so a
    # store of thousands of software stays linear (a scan of *seen* per row stalled the loop).
    by_product: dict[str, list[Key]] = {}

    def add(
        vendor: str,
        product: str,
        cpe: str,
        version: str,
        versions: list[str],
        source: str,
        purl: str = "",
        families: list[str] | None = None,
    ) -> None:
        vendor, product = vendor.strip(), product.strip()
        if not product:
            return
        key = (_key(vendor), _key(product))
        if key not in seen and not vendor:
            # A product with no vendor is the one listed software of that product, if only one.
            same = by_product.get(key[1]) or []
            key = same[0] if len(same) == 1 else key
        held = seen.get(key)
        if held is not None:
            held["cpe"] = held["cpe"] or cpe.strip()
            return
        entry = {
            "product": product,
            "vendor": vendor,
            "cpe": cpe.strip(),
            "version": version.strip(),
            "versions": versions,
            "label": display_name(vendor, product),
            "version_source": source,
            # The identity the matcher compares before the name (#2036): empty when not known.
            "purl": purl.strip(),
            "os_families": list(families or []),
        }
        seen[key] = entry
        by_product.setdefault(key[1], []).append(key)
        out.append(entry)

    for soft in software:
        known = sorted(
            {
                str(v).strip()
                for v in soft.get("versions") or ()
                if str(v or "").strip() and str(v).strip() != identity.UNKNOWN_VERSION
            }
        )
        add(
            str(soft.get("vendor") or ""),
            str(soft.get("product") or ""),
            str(soft.get("cpe") or ""),
            known[0] if len(known) == 1 else "",
            known,
            "software",
            str(soft.get("purl") or ""),
            [str(f) for f in soft.get("os_families") or ()],
        )
    return out


#: Seconds a :func:`matcher_software` answer is reused for the same organization (#6248). The read
#: joins every installation of the estate to its asset (the most frequent statement timing out on
#: ctem.one, recomputed by every pass and request); a write of this module drops the answer at once
#: in this process, another process sees it at most this late.
MATCHER_CACHE_TTL_SECONDS = 60.0
_MATCHER_CACHE_MAX = 32
#: (organization, versions, os_families) -> (read at, answer).
_MatcherKey = tuple[str, bool, bool]
_matcher_cache: dict[_MatcherKey, tuple[float, list[dict[str, Any]]]] = {}
#: The reads in flight: a concurrent caller for the same key awaits the one read (#6248).
_matcher_inflight: dict[_MatcherKey, asyncio.Future[list[dict[str, Any]]]] = {}
#: Moved by every invalidation: a read that started before it never fills the cache.
_matcher_epoch = 0


def invalidate_matcher_cache(organization_id: uuid.UUID | str | None = None) -> None:
    """Drop the cached :func:`matcher_software` answers of *organization_id* (every one when ``None``).

    Called by every writer of the software store of this module (sync, create, update, delete,
    attach, detach), so a reader in this process never gets an answer older than the write. The
    reads in flight are dropped too: a caller arriving after the write starts its own read instead
    of joining one that started before it (the callers already waiting keep their read).
    """
    global _matcher_epoch
    _matcher_epoch += 1
    if organization_id is None:
        _matcher_cache.clear()
        _matcher_inflight.clear()
        _product_keys_cache.clear()
        _product_keys_inflight.clear()
        return
    org = str(organization_id)
    for key in [k for k in _matcher_cache if k[0] == org]:
        _matcher_cache.pop(key, None)
    for key in [k for k in _matcher_inflight if k[0] == org]:
        _matcher_inflight.pop(key, None)
    _product_keys_cache.pop(org, None)
    _product_keys_inflight.pop(org, None)


def _generation_key(organization_id: uuid.UUID | str) -> str:
    return f"inventory:software-store:generation:{organization_id}"


async def store_generation(client: Any, organization_id: uuid.UUID) -> int:
    """The generation of *organization_id*'s software store, shared by every process through Redis (#6276).

    Moved by every committed write of this module (the inventory rebuild's software sync included),
    so a cache built from the store and the inventory (the CTEM matcher stack) is keyed on what it
    is built from, never on the organization profile. ``0`` before the first write is counted.
    """
    raw = await client.get(_generation_key(organization_id))
    try:
        return int(raw or 0)
    except (TypeError, ValueError):
        return 0


#: The generation bumps in flight, kept referenced until they end.
_generation_bumps: set[asyncio.Task[None]] = set()


async def _bump_generation(organization_id: uuid.UUID) -> None:
    try:
        from app.core.redis import redis_client

        client = await redis_client()
        await client.incr(_generation_key(organization_id))
    except Exception:  # no Redis: the caches keyed on it are not shared either, their TTL bounds them
        logger.info("Software store generation not moved for %s", organization_id, exc_info=True)


def _after_commit(organization_id: uuid.UUID) -> None:
    invalidate_matcher_cache(organization_id)
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    task = loop.create_task(_bump_generation(organization_id))
    _generation_bumps.add(task)
    task.add_done_callback(_generation_bumps.discard)


def invalidate_for_write(db: AsyncSession, organization_id: uuid.UUID) -> None:
    """Drop the cached answers now and again once *db* commits the write (#6248), and move the
    store's generation (:func:`store_generation`) at the commit (#6276).

    The second drop closes the window where a read between the write and its commit would
    cache the answer from before the write.
    """
    invalidate_matcher_cache(organization_id)
    sync_session = getattr(db, "sync_session", None)
    if sync_session is None:
        return
    from sqlalchemy import event

    event.listen(sync_session, "after_commit", lambda _s: _after_commit(organization_id), once=True)


#: organization -> (read at, its distinct stored product keys) (#6248).
_product_keys_cache: dict[str, tuple[float, tuple[str, ...]]] = {}
_product_keys_inflight: dict[str, asyncio.Future[tuple[str, ...]]] = {}


async def stored_product_keys(db: AsyncSession, organization_id: uuid.UUID) -> tuple[str, ...]:
    """The distinct ``product_key`` values of the installations of *organization_id*, sorted (#6248).

    ``SELECT DISTINCT product_key`` over every installation of the estate timed out on the
    ctem.one primary, read again by the cases list, the CVE matcher and every recheck pass for the
    same answer. Kept :data:`MATCHER_CACHE_TTL_SECONDS` per organization, dropped with the
    matcher answers by :func:`invalidate_matcher_cache` (every writer of the installations calls
    it), and concurrent callers share one read in flight. A failed read is never cached and fails
    every waiter (never an empty answer).
    """
    org = str(organization_id)
    hit = _product_keys_cache.get(org)
    if hit is not None and time.monotonic() - hit[0] <= MATCHER_CACHE_TTL_SECONDS:
        return hit[1]
    pending = _product_keys_inflight.get(org)
    if pending is not None:
        try:
            return await asyncio.shield(pending)
        except asyncio.CancelledError:
            if not pending.cancelled():
                raise
            return await stored_product_keys(db, organization_id)
    epoch = _matcher_epoch
    future: asyncio.Future[tuple[str, ...]] = asyncio.get_running_loop().create_future()
    _product_keys_inflight[org] = future
    try:
        soft = OrganizationAssetSoftware
        rows = (
            (await db.execute(select(soft.product_key).where(soft.organization_id == organization_id).distinct()))
            .scalars()
            .all()
        )
        answer = tuple(sorted({str(k) for k in rows if k is not None}))
    except asyncio.CancelledError:
        future.cancel()
        raise
    except BaseException as exc:
        future.set_exception(exc)
        future.exception()  # retrieved: a failure nobody waited on is not logged as lost
        raise
    finally:
        if _product_keys_inflight.get(org) is future:
            _product_keys_inflight.pop(org, None)
    future.set_result(answer)
    if epoch == _matcher_epoch:
        while len(_product_keys_cache) >= _MATCHER_CACHE_MAX:
            _product_keys_cache.pop(min(_product_keys_cache, key=lambda k: _product_keys_cache[k][0]))
        _product_keys_cache[org] = (time.monotonic(), answer)
    return answer


def _matcher_copy(answer: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """A copy a caller may change without changing the cached answer."""
    return [{**e, "versions": list(e["versions"]), "os_families": list(e["os_families"])} for e in answer]


async def matcher_software(
    db: AsyncSession, organization_id: uuid.UUID, *, versions: bool = True, os_families: bool = True
) -> list[dict[str, Any]]:
    """The software entities of *organization_id* with the versions installed, for :func:`matcher_entries`.

    Read once per organization and :data:`MATCHER_CACHE_TTL_SECONDS` (#6248): the CTEM passes,
    the scope gate of every request and the posture inputs ask the same answer many times a
    minute, and concurrent callers share one read in flight. A read that fails is not cached
    and fails every caller that waited on it, never answers an empty list.
    """
    key: _MatcherKey = (str(organization_id), versions, os_families)
    hit = _matcher_cache.get(key)
    if hit is not None and time.monotonic() - hit[0] <= MATCHER_CACHE_TTL_SECONDS:
        return _matcher_copy(hit[1])
    pending = _matcher_inflight.get(key)
    if pending is not None:
        try:
            return _matcher_copy(await asyncio.shield(pending))
        except asyncio.CancelledError:
            if not pending.cancelled():
                raise
            # The reader this caller waited on was cancelled, not this caller: it reads itself.
            return await matcher_software(db, organization_id, versions=versions, os_families=os_families)
    epoch = _matcher_epoch
    future: asyncio.Future[list[dict[str, Any]]] = asyncio.get_running_loop().create_future()
    _matcher_inflight[key] = future
    try:
        answer = await _read_matcher_software(db, organization_id, versions=versions, os_families=os_families)
    except asyncio.CancelledError:
        future.cancel()
        raise
    except BaseException as exc:
        future.set_exception(exc)
        future.exception()  # retrieved: a failure nobody waited on is not logged as lost
        raise
    finally:
        if _matcher_inflight.get(key) is future:
            _matcher_inflight.pop(key, None)
    future.set_result(answer)
    if epoch == _matcher_epoch:
        while len(_matcher_cache) >= _MATCHER_CACHE_MAX:
            _matcher_cache.pop(min(_matcher_cache, key=lambda k: _matcher_cache[k][0]))
        _matcher_cache[key] = (time.monotonic(), answer)
    return _matcher_copy(answer)


async def _read_matcher_software(
    db: AsyncSession, organization_id: uuid.UUID, *, versions: bool, os_families: bool
) -> list[dict[str, Any]]:
    """The uncached read of :func:`matcher_software`.

    *versions* ``False`` skips the versions read and *os_families* ``False`` the
    installations join (#3164): a reader that never looks at them (the software
    count of the fleet setup, the posture inputs stamp, which hashes no OS family)
    gets the same entries with those keys empty, without the join over every
    installation and asset of the estate.

    Three reads: the software, then its versions that an installation links
    (a hand-typed software with no installation keeps its typed versions), then
    the OS family of each asset running it (#2036): ``os_families`` is empty when
    one of those assets reports none, so an unknown OS never rejects a match.
    """
    soft = OrganizationSoftware
    rows = (
        await db.execute(
            select(soft.id, soft.vendor, soft.product, soft.cpe, soft.purl, soft.vendor_key, soft.product_key)
            .where(soft.organization_id == organization_id)
            .order_by(soft.name_key, soft.id)
        )
    ).all()
    ver = OrganizationSoftwareVersion
    installed: dict[uuid.UUID, list[str]] = {}
    if versions:
        for software_id, version in (
            await db.execute(select(ver.software_id, ver.version).where(ver.organization_id == organization_id))
        ).all():
            installed.setdefault(software_id, []).append(str(version))
    inst = OrganizationAssetSoftware
    families: dict[uuid.UUID, list[Any]] = {}
    if os_families:
        known = asset_platforms(organization_id)
        for software_id, family in (
            await db.execute(
                select(ver.software_id, known.c.platform)
                .join(inst, inst.software_version_id == ver.id)
                .join(known, known.c.id == inst.asset_id)
                .where(ver.organization_id == organization_id, inst.organization_id == organization_id)
                .distinct()
            )
        ).all():
            families.setdefault(software_id, []).append(family)
    # The matcher reads a product across its ecosystems (#3910): the records of one vendor and
    # product (``tar`` of npm and of cargo) answer one entry with every version installed. A
    # purl is kept only when they share it, so no ecosystem's version is rejected by another's.
    merged: dict[Key, dict[str, Any]] = {}
    for sid, vendor, product, cpe, purl, vendor_key, product_key in rows:
        held = merged.get((vendor_key, product_key))
        if held is None:
            merged[(vendor_key, product_key)] = {
                "vendor": vendor,
                "product": product,
                "cpe": cpe,
                "purl": purl or "",
                "versions": list(installed.get(sid, [])),
                "families": list(families.get(sid, [])),
            }
            continue
        held["cpe"] = held["cpe"] or cpe
        if (held["purl"] or "") != (purl or ""):
            held["purl"] = ""
        held["versions"].extend(installed.get(sid, []))
        held["families"].extend(families.get(sid, []))
    return [
        {
            "vendor": entry["vendor"],
            "product": entry["product"],
            "cpe": entry["cpe"],
            "purl": entry["purl"],
            "versions": entry["versions"],
            "os_families": identity_match.os_families(entry["families"]),
        }
        for entry in merged.values()
    ]


def entry_count(keys: Iterable[Key]) -> int:
    """``len(matcher_entries(software))`` from the software's ``(vendor_key, product_key)`` alone (#3164).

    *keys* are the stored keys in the order :func:`matcher_software` reads the software
    (``name_key``, then ``id``): a vendor-less entry folds into the one entry of the same
    product already seen, as :func:`matcher_entries` does, so the order counts. The count
    never needs the versions, the CPE or the OS families, so the rows are never built.
    """
    seen: set[Key] = set()
    by_product: dict[str, list[Key]] = {}

    def add(vendor_key: str, product_key: str) -> None:
        if not product_key:
            return
        key = (vendor_key, product_key)
        if key not in seen and not vendor_key:
            same = by_product.get(product_key) or []
            key = same[0] if len(same) == 1 else key
        if key in seen:
            return
        seen.add(key)
        by_product.setdefault(product_key, []).append(key)

    for vendor_key, product_key in keys:
        add(vendor_key, product_key)
    return len(seen)


async def software_entry_keys(db: AsyncSession, organization_id: uuid.UUID) -> list[Key]:
    """The ``(vendor_key, product_key)`` of every software, in :func:`matcher_software`'s order (#3164).

    Two short columns instead of the five-column rows and their dictionaries: what
    :func:`entry_count` reads to count the software of the fleet setup.
    """
    soft = OrganizationSoftware
    rows = await db.execute(
        select(soft.vendor_key, soft.product_key)
        .where(soft.organization_id == organization_id)
        .order_by(soft.name_key, soft.id)
    )
    return [(str(vendor or ""), str(product or "")) for vendor, product in rows.all()]


async def software_with_product_count(db: AsyncSession, organization_id: uuid.UUID) -> int | None:
    """``len(matcher_entries(matcher_software(...)))``, counted in SQL (#3164).

    :func:`matcher_entries` keeps one entry per vendor and product, and :func:`matcher_software`
    answers one per ``(vendor_key, product_key)`` whatever its ecosystems (#3910), so the entries
    are the distinct keys whose product is not blank. The one exception is a software with no
    vendor, which the matcher may fold into the one vendored software of the same product: when
    any software with a product
    has no vendor, ``None`` says the caller counts the entries themselves. The fleet setup's
    cold count read every row to count them (1 s on ctem.one).
    """
    soft = OrganizationSoftware
    named = func.btrim(func.coalesce(soft.product, "")) != ""
    vendorless = func.btrim(func.coalesce(soft.vendor, "")) == ""
    total, without_vendor = (
        await db.execute(
            select(
                func.count(distinct(tuple_(soft.vendor_key, soft.product_key))), func.count().filter(vendorless)
            ).where(soft.organization_id == organization_id, named)
        )
    ).one()
    if without_vendor:
        return None
    return int(total or 0)


# ── Writes: an administrator's software (#1495, slice 1b) ──────────────


class SoftwareError(ValueError):
    """A software write refused; ``status`` is the HTTP status the API answers (404, 409 or 422)."""

    def __init__(self, message: str, status: int = 422) -> None:
        super().__init__(message)
        self.status = status


def _check_cpe(cpe: str) -> str:
    cpe = (cpe or "").strip()
    if cpe and not (cpe.startswith("cpe:2.3:") and len(cpe.split(":")) >= 13):
        raise SoftwareError("cpe must be a CPE 2.3 formatted string (cpe:2.3:part:vendor:product:version:...)")
    return cpe


def _check_type(software_type: str) -> str:
    software_type = (software_type or "application").strip()
    if software_type not in SOFTWARE_TYPES:
        raise SoftwareError(f"type must be one of {', '.join(SOFTWARE_TYPES)}")
    return software_type


async def _software(db: AsyncSession, organization_id: uuid.UUID, software_id: uuid.UUID) -> OrganizationSoftware:
    soft = (
        await db.execute(
            select(OrganizationSoftware).where(
                OrganizationSoftware.organization_id == organization_id, OrganizationSoftware.id == software_id
            )
        )
    ).scalar_one_or_none()
    if soft is None:
        raise SoftwareError("Software not found", 404)
    return soft


def _resolve(soft: OrganizationSoftware) -> None:
    resolved = identity.resolve_cpe(soft.vendor, soft.product, "", reported=(), override=soft.cpe_override or "")
    if resolved["confidence"] == "override" or soft.origin == "manual":
        soft.cpe = _cut(resolved["cpe"], 300)
        soft.cpe_state = resolved["confidence"]


async def create_software(
    db: AsyncSession,
    organization_id: uuid.UUID,
    *,
    vendor: str,
    product: str,
    name: str = "",
    software_type: str = "application",
    description: str = "",
    cpe: str = "",
    purl: str = "",
    version: str = "",
    source: str = "manual",
) -> dict[str, Any]:
    """Declare a software (``origin`` ``manual``); 409 when the vendor and product already exist.

    *version*, when given, is the version the organization runs: stored as a
    version of the software (a hand-typed software keeps its typed versions).
    *source* is who declared it: ``manual`` for a person, else the platform an
    import read it from (``openaev``, #5261); no installation backs it either way,
    so a rebuild keeps it.
    """
    invalidate_for_write(db, organization_id)
    product = _cut(product, 200)
    if not product:
        raise SoftwareError("product is required")
    vendor = _cut(vendor, 200)
    key = (_key(vendor)[:200], _key(product)[:200])
    ecosystem = purl_ecosystem(purl)
    taken = (
        await db.execute(
            select(OrganizationSoftware.id).where(
                OrganizationSoftware.organization_id == organization_id,
                OrganizationSoftware.vendor_key == key[0],
                OrganizationSoftware.product_key == key[1],
                OrganizationSoftware.ecosystem == ecosystem,
            )
        )
    ).scalar_one_or_none()
    if taken is not None:
        raise SoftwareError("A software with this vendor and product already exists", 409)
    soft = OrganizationSoftware(
        id=uuid.uuid4(),
        organization_id=organization_id,
        vendor=vendor,
        product=product,
        vendor_key=key[0],
        product_key=key[1],
        ecosystem=ecosystem,
        name=_cut(name, 300) or _cut(display_name(vendor, product), 300),
        software_type=_check_type(software_type),
        description=_cut(description, 2000),
        cpe_override=_check_cpe(cpe),
        purl=_cut(purl, 500),
        origin="manual",
        sources=[_cut(source, 80).lower() or "manual"],
    )
    soft.name_key = _key(soft.name)[:300]
    _resolve(soft)
    db.add(soft)
    await db.flush()
    typed_version = _cut(version, 100)
    if typed_version and typed_version != identity.UNKNOWN_VERSION:
        db.add(
            OrganizationSoftwareVersion(
                id=uuid.uuid4(),
                organization_id=organization_id,
                software_id=soft.id,
                version=typed_version,
                cpe=_cut(version_cpe(soft.cpe, typed_version), 300),
            )
        )
        await db.flush()
    return _software_dict(soft)


async def software_keys(db: AsyncSession, organization_id: uuid.UUID) -> set[Key]:
    """The ``(vendor, product)`` keys of every software of *organization_id* (one read)."""
    soft = OrganizationSoftware
    rows = await db.execute(select(soft.vendor_key, soft.product_key).where(soft.organization_id == organization_id))
    return {(str(vendor), str(product)) for vendor, product in rows.all()}


#: The fields of a hand-typed software an administrator may change; a synced one takes ``cpe_override`` only.
EDITABLE_FIELDS: tuple[str, ...] = ("name", "type", "description", "purl", "cpe_override")


async def update_software(
    db: AsyncSession, organization_id: uuid.UUID, software_id: uuid.UUID, changes: Mapping[str, Any]
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Change a software; answers it and the fields changed (``{field: [before, after]}``).

    A synced software is read-only but for its CPE override (422 for any other
    field): its name, type and versions come from its sources.
    """
    invalidate_for_write(db, organization_id)
    soft = await _software(db, organization_id, software_id)
    unknown = set(changes) - set(EDITABLE_FIELDS)
    if unknown:
        raise SoftwareError(f"Unknown field(s): {', '.join(sorted(unknown))}")
    if soft.origin != "manual" and set(changes) - {"cpe_override"}:
        raise SoftwareError("A synced software is read-only; only its CPE override can be set")
    before = _software_dict(soft)
    if "name" in changes:
        soft.name = _cut(changes["name"], 300) or _cut(display_name(soft.vendor, soft.product), 300)
        soft.name_key = _key(soft.name)[:300]
    if "type" in changes:
        soft.software_type = _check_type(str(changes["type"] or ""))
    if "description" in changes:
        soft.description = _cut(changes["description"], 2000)
    if "purl" in changes:
        await _change_purl(db, organization_id, soft, _cut(changes["purl"], 500))
    if "cpe_override" in changes:
        soft.cpe_override = _check_cpe(str(changes["cpe_override"] or ""))
        if soft.origin == "manual" or soft.cpe_override:
            _resolve(soft)
        else:
            # The override is cleared on a synced software: the next rebuild resolves its CPE from its sources.
            soft.cpe, soft.cpe_state = "", "unresolved"
    await db.flush()
    after = _software_dict(soft)
    changed = {f: [before[f], after[f]] for f in EDITABLE_FIELDS if before[f] != after[f]}
    return after, changed


async def _change_purl(db: AsyncSession, organization_id: uuid.UUID, soft: OrganizationSoftware, purl: str) -> None:
    """Set a hand-typed software's purl and the ecosystem it names, its hand attachments with it (#3910).

    The ecosystem is part of the software key: it follows the purl, so the next sync keys the
    attachments onto this record. 409 when another software already holds the new key.
    """
    ecosystem = purl_ecosystem(purl)
    if ecosystem != (soft.ecosystem or ""):
        taken = (
            await db.execute(
                select(OrganizationSoftware.id).where(
                    OrganizationSoftware.organization_id == organization_id,
                    OrganizationSoftware.vendor_key == soft.vendor_key,
                    OrganizationSoftware.product_key == soft.product_key,
                    OrganizationSoftware.ecosystem == ecosystem,
                    OrganizationSoftware.id != soft.id,
                )
            )
        ).scalar_one_or_none()
        if taken is not None:
            raise SoftwareError("A software with this vendor, product and ecosystem already exists", 409)
    for doc in await _hand_documents(db, organization_id):
        components = list(doc.components or [])
        if any(_is_component_of(c, soft) for c in components):
            doc.components = [{**c, "purl": purl} if _is_component_of(c, soft) else c for c in components]
    soft.purl = purl
    soft.ecosystem = ecosystem


async def _hand_documents(db: AsyncSession, organization_id: uuid.UUID) -> list[Any]:
    from app.models.organization_asset import OrganizationAssetSbom
    from app.services.inventory.asset_store import HAND_SOFTWARE_FORMAT

    return list(
        (
            await db.execute(
                select(OrganizationAssetSbom).where(
                    OrganizationAssetSbom.organization_id == organization_id,
                    OrganizationAssetSbom.format == HAND_SOFTWARE_FORMAT,
                )
            )
        )
        .scalars()
        .all()
    )


def _is_component_of(component: Mapping[str, Any], soft: OrganizationSoftware) -> bool:
    """Whether a hand-document component is an attachment of *soft*: vendor, product and ecosystem (#3910)."""
    return (
        _key(component.get("vendor")) == soft.vendor_key
        and _key(component.get("product")) == soft.product_key
        and purl_ecosystem(component.get("purl")) == (soft.ecosystem or "")
    )


async def delete_software(db: AsyncSession, organization_id: uuid.UUID, software_id: uuid.UUID) -> dict[str, Any]:
    """Delete a hand-typed software and its hand attachments (422 for a synced one); the caller rebuilds."""
    invalidate_for_write(db, organization_id)
    soft = await _software(db, organization_id, software_id)
    if soft.origin != "manual":
        raise SoftwareError("A synced software cannot be deleted; it goes when no source reports it")
    gone = _software_dict(soft)
    detached = 0
    for doc in await _hand_documents(db, organization_id):
        kept = [c for c in doc.components or [] if not _is_component_of(c, soft)]
        detached += len(doc.components or []) - len(kept)
        if kept:
            doc.components = kept
        else:
            await db.delete(doc)
    await db.delete(soft)
    await db.flush()
    return {**gone, "detached": detached}


async def _anchor(db: AsyncSession, organization_id: uuid.UUID, asset_id: uuid.UUID) -> tuple[str, str]:
    from app.models.organization_asset import OrganizationAssetSource

    anchor = (
        await db.execute(
            select(OrganizationAssetSource.source, OrganizationAssetSource.external_id)
            .join(OrganizationAsset, OrganizationAsset.id == OrganizationAssetSource.asset_id)
            .where(OrganizationAsset.organization_id == organization_id, OrganizationAsset.id == asset_id)
            .order_by(OrganizationAssetSource.source, OrganizationAssetSource.external_id)
            .limit(1)
        )
    ).first()
    if anchor is None:
        raise SoftwareError("Asset not found", 404)
    return str(anchor[0]), str(anchor[1])


async def attach_software(
    db: AsyncSession,
    organization_id: uuid.UUID,
    software_id: uuid.UUID,
    asset_id: uuid.UUID,
    *,
    version: str = "",
    author_user_id: uuid.UUID | None = None,
) -> dict[str, Any]:
    """Attach a hand-typed software to an asset at *version* (``unknown`` when empty); the caller rebuilds.

    The attachment is a component of the asset's hand document, anchored on its
    first source record, so it follows the asset through every rebuild and merge.
    Attaching the same version again changes nothing; a synced software is
    attached by its sources only (422).
    """
    invalidate_for_write(db, organization_id)
    from datetime import UTC
    from datetime import datetime as _dt

    from app.models.organization_asset import OrganizationAssetSbom
    from app.services.inventory.asset_store import HAND_SOFTWARE_FORMAT

    soft = await _software(db, organization_id, software_id)
    if soft.origin != "manual":
        raise SoftwareError("A synced software is attached by its sources; type the software by hand to attach it")
    source, external_id = await _anchor(db, organization_id, asset_id)
    version = _cut(version, 100) or identity.UNKNOWN_VERSION
    doc = (
        await db.execute(
            select(OrganizationAssetSbom).where(
                OrganizationAssetSbom.organization_id == organization_id,
                OrganizationAssetSbom.anchor_source == source,
                OrganizationAssetSbom.anchor_external_id == external_id,
                OrganizationAssetSbom.document_key == HAND_SOFTWARE_FORMAT,
            )
        )
    ).scalar_one_or_none()
    if doc is None:
        doc = OrganizationAssetSbom(
            organization_id=organization_id,
            anchor_source=source,
            anchor_external_id=external_id,
            document_key=HAND_SOFTWARE_FORMAT,
            format=HAND_SOFTWARE_FORMAT,
            file_name="",
            components=[],
        )
        db.add(doc)
    components = list(doc.components or [])
    entry = {
        "vendor": soft.vendor,
        "product": soft.product,
        "version": version,
        "cpe": version_cpe(soft.cpe, version),
        "purl": soft.purl,
        "bundled_in": "",
    }
    added = not any(_is_component_of(c, soft) and str(c.get("version")) == version for c in components)
    if added:
        doc.components = [*components, entry]
        doc.author_user_id = author_user_id
        doc.imported_at = _dt.now(UTC)
    await db.flush()
    return {"software_id": str(soft.id), "asset_id": str(asset_id), "version": version, "added": added}


async def software_by_name(
    db: AsyncSession, organization_id: uuid.UUID, vendor: str, product: str
) -> OrganizationSoftware | None:
    """The software keyed *vendor* *product*, a hand-typed one first when several ecosystems share the key."""
    vendor_key, product_key = _key(_cut(vendor, 200))[:200], _key(_cut(product, 200))[:200]
    if not product_key:
        raise SoftwareError("product is required")
    found = list(
        (
            await db.execute(
                select(OrganizationSoftware).where(
                    OrganizationSoftware.organization_id == organization_id,
                    OrganizationSoftware.vendor_key == vendor_key,
                    OrganizationSoftware.product_key == product_key,
                )
            )
        )
        .scalars()
        .all()
    )
    found.sort(key=lambda s: (s.origin != "manual", s.ecosystem or ""))
    return found[0] if found else None


async def attach_software_by_name(
    db: AsyncSession,
    organization_id: uuid.UUID,
    asset_id: uuid.UUID,
    *,
    vendor: str,
    product: str,
    version: str = "",
    author_user_id: uuid.UUID | None = None,
) -> dict[str, Any]:
    """Attach *vendor* *product* to an asset at *version*, typing the software by hand when absent (#4025).

    The agent's path to what the asset page does: a synced software of the
    same key is refused as :func:`attach_software` refuses it. The caller rebuilds.
    """
    soft = await software_by_name(db, organization_id, vendor, product)
    created = soft is None
    if soft is None:
        made = await create_software(db, organization_id, vendor=vendor, product=product)
        software_id = uuid.UUID(made["id"])
    else:
        software_id = soft.id
    result = await attach_software(
        db, organization_id, software_id, asset_id, version=version, author_user_id=author_user_id
    )
    return {**result, "created": created}


async def detach_software(
    db: AsyncSession, organization_id: uuid.UUID, software_id: uuid.UUID, asset_id: uuid.UUID, *, version: str = ""
) -> int:
    """Remove a hand attachment from an asset (every version when *version* is empty); answers how many went.

    404 when the asset holds no hand attachment of that software; the caller rebuilds.
    """
    invalidate_for_write(db, organization_id)
    from app.services.inventory.asset_store import HAND_SOFTWARE_FORMAT

    soft = await _software(db, organization_id, software_id)
    source, external_id = await _anchor(db, organization_id, asset_id)
    removed = 0
    for doc in await _hand_documents(db, organization_id):
        if (doc.anchor_source, doc.anchor_external_id, doc.document_key) != (source, external_id, HAND_SOFTWARE_FORMAT):
            continue
        kept = [
            c
            for c in doc.components or []
            if not (_is_component_of(c, soft) and (not version or str(c.get("version")) == version))
        ]
        removed += len(doc.components or []) - len(kept)
        if kept:
            doc.components = kept
        else:
            await db.delete(doc)
    if not removed:
        raise SoftwareError("This asset holds no hand attachment of this software", 404)
    await db.flush()
    return removed


# ── CSV export ────────────────────────────────────────────────────────

#: The columns of the software CSV, in order.
CSV_COLUMNS: tuple[str, ...] = (
    "name",
    "vendor",
    "product",
    "type",
    "cpe",
    "cpe_state",
    "purl",
    "ecosystem",
    "origin",
    "sources",
    "version_count",
    "asset_count",
    "has_unknown_version",
    "first_seen",
    "last_seen",
)
#: The most rows one export writes.
MAX_CSV_ROWS = 50_000


def _csv_cell(value: Any) -> str:
    """A cell a spreadsheet never runs as a formula (``=``, ``+``, ``-``, ``@``, tab and CR are prefixed with ``'``)."""
    if isinstance(value, list):
        value = "; ".join(str(v) for v in value)
    text_value = "" if value is None else str(value)
    return f"'{text_value}" if text_value[:1] in ("=", "+", "-", "@", "\t", "\r") else text_value


async def software_csv(db: AsyncSession, organization_id: uuid.UUID, **filters: Any) -> str:
    """The software list as CSV (the filters of :func:`list_software`), at most :data:`MAX_CSV_ROWS` rows."""
    import csv
    import io

    out = io.StringIO()
    writer = csv.writer(out, lineterminator="\n")
    writer.writerow(CSV_COLUMNS)
    offset = 0
    while offset < MAX_CSV_ROWS:
        page = await list_software(db, organization_id, offset=offset, limit=MAX_PAGE, **filters)
        for item in page.items:
            writer.writerow([_csv_cell(item[c]) for c in CSV_COLUMNS])
        offset += len(page.items)
        if not page.items or offset >= page.total:
            break
    return out.getvalue()
