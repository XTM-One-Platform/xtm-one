# SPDX-License-Identifier: Apache-2.0

"""Every inventory device that runs a CVE's products, compared before the CVE is closed as not affected (#7269).

The primary asset index holds the devices linked to a primary asset. "Every device is fixed" is a statement on the
whole inventory, so it is read here: linked or not, by the installed software rows, the products a record declares and
the operating system it reports. The devices are read grouped by what they run (the same versions, platform and kind),
so ten thousand workstations on thirty versions are thirty groups. ``primary_assets.compare_devices`` judges a
group by the very rule a linked device is judged by.
"""

from __future__ import annotations

import uuid
from collections import OrderedDict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from typing import Any, cast

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

#: The product, declared product and system names of one organization read at most; past it nothing is proven.
MAX_NAMES = 200_000
#: The groups of devices one comparison reads at most; past it nothing is proven.
MAX_GROUPS = 5_000
#: The devices of a group whose id is kept, the most critical first, and the devices one decision is taken on.
DEVICES_KEPT = 50
#: The devices a decision record names per list.
NAMES_KEPT = 10
#: The comparisons (one per set of product names) :class:`InventoryDevices` keeps, oldest use dropped first.
GROUPS_KEPT = 64
_SEPARATOR = "\x1f"
#: Where a row of a group comes from: an installed software row, or the products its record declares.
INSTALLED, DECLARED = "i", "d"


@dataclass(frozen=True)
class DeviceGroup:
    """The devices that run the same versions of the products asked for, on the same platform."""

    #: ``(installed or declared, label, version)``.
    rows: tuple[tuple[str, str, str], ...]
    repository: bool
    os_family: str
    os_version: str
    os_build: str
    count: int
    #: ``(criticality rank, asset id)`` of the first :data:`DEVICES_KEPT`, the most critical first.
    devices: tuple[tuple[int, uuid.UUID], ...]


@dataclass(frozen=True)
class DeviceCheck:
    """What the inventory says of the devices a CVE about to be closed as not affected may concern."""

    #: The devices the signal names that the inventory does not hold.
    missing: tuple[str, ...] = ()
    #: The devices below the fix (the most critical first) and how many there are.
    exposed: tuple[str, ...] = ()
    exposed_total: int = 0
    #: The devices whose version was not read or does not compare, and how many there are.
    unproven: tuple[str, ...] = ()
    unproven_total: int = 0
    #: The version the signal states, below the fix, when it identifies no device of the inventory.
    stated: str = ""
    #: Why the inventory could not be read whole, ``""`` when it was.
    unread: str = ""
    #: How many devices were compared.
    compared: int = 0

    @property
    def held(self) -> str:
        """Why the CVE is not proven to affect nothing, ``""`` when every device is fixed."""
        if self.missing:
            return f"the signal names {_some(self.missing, len(self.missing))}, not in the inventory"
        if self.exposed_total:
            return f"{_some(self.exposed, self.exposed_total)} below the CVE's fix"
        if self.stated:
            return f"the signal states version {self.stated}, below the CVE's fix, on a device it does not identify"
        if self.unproven_total:
            return f"no comparable version read on {_some(self.unproven, self.unproven_total)}"
        return f"the inventory was not read whole ({self.unread})" if self.unread else ""

    @property
    def open_devices(self) -> int:
        """How many devices keep the CVE open, one at least when it is held."""
        return len(self.missing) or self.exposed_total or self.unproven_total or int(bool(self.held))

    def as_record(self) -> dict[str, Any]:
        """The ``reconcile.inventory_devices`` of the decision: what was compared and what prevents the discard."""
        found: dict[str, Any] = {
            "not_in_inventory": list(self.missing[:NAMES_KEPT]),
            "not_in_inventory_total": len(self.missing),
            "below_fix": list(self.exposed[:NAMES_KEPT]),
            "below_fix_total": self.exposed_total,
            "version_not_read": list(self.unproven[:NAMES_KEPT]),
            "version_not_read_total": self.unproven_total,
            "stated_version": self.stated,
            "unread": self.unread,
        }
        return {"compared": self.compared, **{key: value for key, value in found.items() if value}}


def _some(names: Sequence[str], total: int) -> str:
    shown = ", ".join(names[:3])
    more = total - min(3, len(names))
    if not shown:
        return f"{total} device(s)"
    return f"{shown} and {more} more" if more > 0 else shown


@dataclass
class InventoryDevices:
    """The names one organization's inventory runs, and the groups read so far: one per pass, shared by its signals."""

    #: The profile copy the pass decides on when this was started: a newer copy starts another one.
    generation: float | None = None
    #: The installed products, the declared ones and the operating systems, by name.
    names_read: tuple[list[str], list[str], list[str]] = ([], [], [])
    #: What the comparison built of them (``primary_assets``).
    indexes: Any = None
    cut: bool = False
    groups: OrderedDict[tuple[Any, ...], tuple[DeviceGroup, ...]] = field(default_factory=OrderedDict)
    #: The profile rows and the names of the devices a decision named.
    entries: dict[uuid.UUID, tuple[Any, ...]] = field(default_factory=dict)
    names: dict[uuid.UUID, str] = field(default_factory=dict)


@dataclass(frozen=True)
class Labels:
    """The inventory names the references of a CVE may name."""

    products: tuple[str, ...]
    declared: tuple[str, ...]
    families: tuple[str, ...]
    #: Whether a reference names an operating system, so the version each device reports of its own is read.
    system: bool
    by_ref: dict[str, frozenset[str]]


_PRODUCT_NAMES = """
WITH RECURSIVE names AS (
  (SELECT product_key FROM organization_asset_software WHERE organization_id = CAST(:org AS uuid)
    ORDER BY product_key LIMIT 1)
  UNION ALL
  SELECT (SELECT s.product_key FROM organization_asset_software s
           WHERE s.organization_id = CAST(:org AS uuid) AND s.product_key > names.product_key
           ORDER BY s.product_key LIMIT 1)
    FROM names WHERE names.product_key IS NOT NULL
)
SELECT product_key FROM names WHERE product_key IS NOT NULL LIMIT :most
"""
#: A record whose products are not a list gives no row: the function returns none for NULL.
_DECLARED_OF = """
  CROSS JOIN LATERAL jsonb_array_elements_text(
    CASE WHEN jsonb_typeof(r.fields -> 'products') = 'array' THEN r.fields -> 'products' END
  ) AS declared(label)
"""
_DECLARED_NAMES = f"""
SELECT DISTINCT declared.label FROM organization_asset_records r {_DECLARED_OF}
 WHERE r.organization_id = CAST(:org AS uuid) AND r.asset_id IS NOT NULL LIMIT :most
"""  # noqa: S608 - constants of this module, every value is bound


def _reported(name: str) -> str:
    """The SQL text of a record field, written alone or with its source (``{value, source}``)."""
    return f"btrim(coalesce(r.fields -> '{name}' ->> 'value', r.fields ->> '{name}', ''))"


_SYSTEM_NAMES = f"""
SELECT DISTINCT {_reported("os_family")} FROM organization_asset_records r
 WHERE r.organization_id = CAST(:org AS uuid) AND r.asset_id IS NOT NULL LIMIT :most
"""  # noqa: S608 - constants of this module, every value is bound
_RUNS_PRODUCT = f"""
SELECT s.asset_id, '{INSTALLED}' AS kind, s.product_key AS label, s.version FROM organization_asset_software s
 WHERE s.organization_id = CAST(:org AS uuid) AND s.product_key = ANY(CAST(:products AS text[]))
"""  # noqa: S608 - constants of this module, every value is bound
_RUNS_DECLARED = f"""
SELECT r.asset_id, '{DECLARED}', declared.label, '' FROM organization_asset_records r {_DECLARED_OF}
 WHERE r.organization_id = CAST(:org AS uuid) AND r.asset_id IS NOT NULL
   AND declared.label = ANY(CAST(:declared AS text[]))
"""  # noqa: S608 - constants of this module, every value is bound
_RUNS_SYSTEM = f"""
SELECT r.asset_id, '', '', '' FROM organization_asset_records r
 WHERE r.organization_id = CAST(:org AS uuid) AND r.asset_id IS NOT NULL
   AND {_reported("os_family")} = ANY(CAST(:families AS text[]))
"""  # noqa: S608 - constants of this module, every value is bound
#: A record's criticality; a derived one (#7321) as the merge settled it for the asset, so a typed level stands.
_LEVEL = (
    "CASE WHEN r.fields -> 'criticality_derived' ->> 'declared' IS NULL THEN r.criticality"
    " ELSE a.fields -> 'criticality' ->> 'value' END"
)
_NEWEST = "ORDER BY r.last_seen_at DESC NULLS LAST, r.external_id DESC"
_SAYS_VERSION = f"{_reported('os_version')} <> '' OR {_reported('os_build')} <> ''"
#: The rows of each device, what its records say of it (the newest one that says it, as the primary asset index reads
#: them), then the devices that are alike.
_GROUPS = f"""
WITH runs AS ({{runs}}),
devices AS (
  SELECT asset_id, array_agg(DISTINCT kind || CAST(:separator AS text) || label || CAST(:separator AS text) || version) AS rows
    FROM runs WHERE {{among}} GROUP BY asset_id
),
facts AS (
  SELECT r.asset_id,
         bool_or(lower(btrim(r.category)) = 'source_code'
                 OR lower(btrim(coalesce(r.fields ->> 'subcategory', ''))) = 'code_repository') AS repository,
         (array_agg({_reported("os_family")} {_NEWEST}) FILTER (WHERE {_reported("os_family")} <> ''))[1] AS os_family,
         {{versions}},
         max(CASE {_LEVEL} WHEN 'very_high' THEN 4 WHEN 'high' THEN 3 WHEN 'medium' THEN 2 WHEN 'low' THEN 1
             ELSE 0 END) AS rank
    FROM organization_asset_records r JOIN devices USING (asset_id)
    LEFT JOIN organization_assets a ON a.id = r.asset_id
   WHERE r.organization_id = CAST(:org AS uuid) GROUP BY r.asset_id
)
SELECT d.rows, coalesce(f.repository, false), coalesce(f.os_family, ''), coalesce(f.os_version, ''),
       coalesce(f.os_build, ''), count(*),
       (array_agg(coalesce(f.rank, 0)::text || d.asset_id::text
                  ORDER BY coalesce(f.rank, 0) DESC, d.asset_id))[1:CAST(:kept AS integer)]
  FROM devices d LEFT JOIN facts f USING (asset_id)
 GROUP BY 1, 2, 3, 4, 5 LIMIT :most
"""  # noqa: S608 - constants of this module, every value is bound
_VERSIONS = ",\n".join(
    f"(array_agg({_reported(name)} {_NEWEST}) FILTER (WHERE {_SAYS_VERSION}))[1] AS {name}"
    for name in ("os_version", "os_build")
)
_NO_VERSIONS = "'' AS os_version, '' AS os_build"


async def read_names(db: AsyncSession, organization_id: uuid.UUID, generation: float | None) -> InventoryDevices:
    """What the inventory of *organization_id* runs, by name: three reads, once per pass. Raises when one fails."""
    params = {"org": str(organization_id), "most": MAX_NAMES + 1}
    read = [
        [str(name) for (name,) in (await db.execute(text(sql), params)).all() if str(name or "").strip()]
        for sql in (_PRODUCT_NAMES, _DECLARED_NAMES, _SYSTEM_NAMES)
    ]
    installed, declared, reported = read
    cut = any(len(names) > MAX_NAMES for names in read)
    return InventoryDevices(generation=generation, names_read=(installed, declared, reported), cut=cut)


async def read_groups(
    db: AsyncSession,
    organization_id: uuid.UUID,
    held: InventoryDevices,
    labels: Labels,
    only: tuple[uuid.UUID, ...] | None,
) -> tuple[DeviceGroup, ...]:
    """The devices running *labels*, by what they run; the asset ids *only* when given (never kept)."""
    key = (labels.products, labels.declared, labels.families, labels.system)
    if only is None and key in held.groups:
        held.groups.move_to_end(key)
        return held.groups[key]
    parts = [
        sql
        for sql, wanted in (
            (_RUNS_PRODUCT, labels.products),
            (_RUNS_DECLARED, labels.declared),
            (_RUNS_SYSTEM, labels.families),
        )
        if wanted
    ]
    if not parts:
        return ()
    params: dict[str, Any] = {
        "org": str(organization_id),
        "separator": _SEPARATOR,
        "kept": max(DEVICES_KEPT, len(only or ())),
        "most": MAX_GROUPS + 1,
    }
    for name, wanted in (("products", labels.products), ("declared", labels.declared), ("families", labels.families)):
        if wanted:
            params[name] = list(wanted)
    if only is not None:
        params["only"] = [str(asset_id) for asset_id in only]
    sql = _GROUPS.format(
        runs="\nUNION ALL\n".join(parts),
        among="asset_id = ANY(CAST(CAST(:only AS text[]) AS uuid[]))" if only is not None else "true",
        versions=_VERSIONS if labels.system else _NO_VERSIONS,
    )
    rows = (await db.execute(text(sql), params)).all()
    found = tuple(_group(row) for row in rows)
    if only is None:
        held.groups[key] = found
        while len(held.groups) > GROUPS_KEPT:
            held.groups.popitem(last=False)
    return found


def _group(row: Any) -> DeviceGroup:
    rows, repository, os_family, os_version, os_build, count, devices = row
    split = (tuple(str(r).split(_SEPARATOR)) for r in rows)
    return DeviceGroup(
        rows=tuple((kind, label, version) for kind, label, version in split if kind),
        repository=bool(repository),
        os_family=str(os_family),
        os_version=str(os_version),
        os_build=str(os_build),
        count=int(count),
        devices=tuple((int(d[0]), uuid.UUID(d[1:])) for d in devices),
    )


def first_devices(groups: Iterable[DeviceGroup], most: int) -> list[uuid.UUID]:
    """The ids of the *most* critical devices of *groups*."""
    ranked = sorted((d for g in groups for d in g.devices), key=lambda d: (-d[0], str(d[1])))
    return [asset_id for _rank, asset_id in ranked[:most]]


async def names_of(db: AsyncSession, held: InventoryDevices, ids: list[uuid.UUID]) -> list[str]:
    from app.models.organization_asset import OrganizationAsset as Asset

    if left := [i for i in ids if i not in held.names]:
        rows = (await db.execute(select(Asset.id, Asset.name).where(Asset.id.in_(left)))).all()
        held.names.update({asset_id: str(name) for asset_id, name in rows})
    return [held.names[i] for i in ids if i in held.names]


async def entries_of(
    db: AsyncSession, organization_id: uuid.UUID, held: InventoryDevices, ids: list[uuid.UUID]
) -> tuple[Any, ...]:
    """The records of the assets *ids* as profile rows, those already read this pass never read again."""
    from app.models.organization_asset_record import OrganizationAssetRecord as Record
    from app.services.inventory.asset_records import record_row
    from app.services.organization.profile import shared_asset_entry

    if left := [i for i in ids if i not in held.entries]:
        query = select(Record).where(Record.organization_id == organization_id, Record.asset_id.in_(left))
        found: dict[uuid.UUID, list[Any]] = {i: [] for i in left}
        for record in (await db.execute(query.order_by(Record.name_key, Record.id))).scalars():
            row = {k: v for k, v in record_row(record).items() if k != "software"}
            try:
                found[cast(uuid.UUID, record.asset_id)].append(shared_asset_entry(row))
            except ValueError:
                continue  # a record a newer release wrote with a field this one does not know
        held.entries.update({asset_id: tuple(rows) for asset_id, rows in found.items()})
    return tuple(entry for i in ids for entry in held.entries[i])
