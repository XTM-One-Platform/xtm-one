# SPDX-License-Identifier: Apache-2.0

"""The merge rule of primary assets: records per source into one primary asset per name (#5263).

``models/inventory_primary_assets.py`` holds the tables. This module is the pure rule
(no I/O), shared by the migration test, the store and the syncs:

- :func:`name_key`: the key a primary asset is merged and linked on (its name, stripped
  and case-folded; ``organization_primary_asset_links.primary_asset_key`` is the same).
- :func:`merge_records`: a list of source records into merged primary assets. A record
  joins the primary asset already holding its ``(source, external_id)`` (a source that
  renamed its row keeps one primary asset), else the one of its name. Fields: a hand
  source (typed, CSV, API, an agent) wins over a module, the first record of a rank
  wins over the next, and an empty field never erases a filled one.

Nothing here knows a source by name: OpenCRQ is a module like any other.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

from app.services.organization.profile import is_platform_source

#: The fields a primary asset carries, merged from its records.
MERGED_FIELDS: tuple[str, ...] = ("business_service", "owner", "criticality", "asset_names")
#: The criticality of a record that states none.
DEFAULT_CRITICALITY = "high"
CRITICALITIES: tuple[str, ...] = ("low", "medium", "high", "critical")


def name_key(name: Any) -> str:
    """The key a primary asset named *name* is merged and linked on ("" for no name)."""
    return str(name or "").strip().casefold()[:200]


@dataclass(frozen=True)
class SourceRecord:
    """What one source says about one primary asset."""

    source: str
    external_id: str
    name: str
    fields: Mapping[str, Any] = field(default_factory=dict)
    sync_id: str = ""

    @property
    def address(self) -> tuple[str, str] | None:
        """``(source, external_id)``, or ``None`` for a row its source gives no id (a typed row)."""
        return (self.source, self.external_id) if self.external_id else None

    @classmethod
    def from_row(cls, row: Mapping[str, Any]) -> SourceRecord:
        """A profile-shaped row (``name``, ``source``, ``external_id``, ``sync_id`` and the fields) as a record."""
        return cls(
            source=str(row.get("source") or "manual").strip().lower() or "manual",
            external_id=str(row.get("external_id") or "").strip()[:200],
            name=str(row.get("name") or "").strip()[:200],
            fields={k: row[k] for k in MERGED_FIELDS if k in row},
            sync_id=str(row.get("sync_id") or "").strip()[:64],
        )


@dataclass
class MergedPrimaryAsset:
    """One primary asset and the records it merges, in their order."""

    name: str
    records: list[SourceRecord] = field(default_factory=list)

    @property
    def key(self) -> str:
        return name_key(self.name)

    @property
    def sources(self) -> list[str]:
        return list(dict.fromkeys(r.source for r in self.records))

    def value(self, name: str) -> Any:
        """The merged value of field *name*: hand sources first, then modules, the first filled value."""
        for record in sorted(self.records, key=lambda r: is_platform_source(r.source)):
            value = record.fields.get(name)
            if value not in (None, "", []):
                return value
        if name == "criticality":
            return DEFAULT_CRITICALITY
        return [] if name == "asset_names" else ""

    def as_row(self) -> dict[str, Any]:
        """The primary asset as the profile and the API serve it: its fields and its ``sources``."""
        names = self.value("asset_names")
        criticality = str(self.value("criticality") or DEFAULT_CRITICALITY).strip().lower()
        return {
            "name": self.name,
            "business_service": str(self.value("business_service") or ""),
            "owner": str(self.value("owner") or ""),
            "criticality": criticality if criticality in CRITICALITIES else DEFAULT_CRITICALITY,
            "asset_names": [str(n) for n in names] if isinstance(names, list) else [],
            "sources": self.sources,
        }


def merge_records(records: Iterable[SourceRecord]) -> list[MergedPrimaryAsset]:
    """*records* merged into primary assets, in the order their first record comes (see the module docstring).

    A record with no name is left out. A hand record's name names the primary asset; a module's
    names it only while no hand record does.
    """
    merged: list[MergedPrimaryAsset] = []
    by_key: dict[str, MergedPrimaryAsset] = {}
    by_address: dict[tuple[str, str], MergedPrimaryAsset] = {}
    for record in records:
        key = name_key(record.name)
        if not key:
            continue
        target = by_address.get(record.address) if record.address else None
        if target is None:
            target = by_key.get(key)
        if target is None:
            target = MergedPrimaryAsset(name=record.name)
            merged.append(target)
            by_key[key] = target
        elif not is_platform_source(record.source) and all(is_platform_source(r.source) for r in target.records):
            # A hand record names the primary asset over a module's name.
            by_key.pop(target.key, None)
            target.name = record.name
            by_key[target.key] = target
        target.records.append(record)
        by_key.setdefault(key, target)
        if record.address:
            by_address[record.address] = target
    return merged
