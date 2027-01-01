# SPDX-License-Identifier: Apache-2.0

"""Row-level writes on the organization profile, for agents (#11888).

``update_organization`` replaces a whole field: an agent filling
the assets from an endpoint manager (Intune, an EDR, a CMDB) would re-send
every row and could overwrite the ones a person typed. This module is the
row path the ``organization_context`` group's ``upsert_inventory_rows``
and ``remove_inventory_rows`` tools stand on:

- assets and asset groups are keyed on ``source`` + ``external_id``; the
  source is the platform the rows come from (``intune``...), never a hand
  source (``manual``, ``csv``, ``api``): a row a person wrote is never
  updated or removed, and an incoming row named like one is refused;
- software products and shipped products (#1432) have no
  source: a new name is added, an existing one is left as it is (never
  overwritten);
- every row is validated with the profile's own models (the taxonomy of the
  CSV and the import paths), a bad row is refused with its reason and the
  others go on;
- the plan is computed without I/O; the caller previews it or saves it as a
  new version. Since #1543 assets and asset groups are records
  (``organization_asset_records``): :func:`plan_record_upsert` and
  :func:`plan_record_remove` plan against the records the call addresses,
  and the record service writes only the rows that differ (no profile
  version, no full-profile copy, no cap).

A row format (:data:`ROW_FORMATS`) turns the raw objects of a platform into profile
rows, by the mapper that platform registers, so an agent passes what the platform
answered and the taxonomy stays XTM One's.
"""

from __future__ import annotations

from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass, field
from typing import Any

from pydantic import BaseModel, ValidationError

from app.services.inventory import person_values
from app.services.inventory.connectors.intune_rows import ROW_MAPPERS
from app.services.organization.profile import (
    CRITICALITY_DERIVED,
    HAND_SOURCES,
    SERVER_FROM_OS,
    SET_BY_PERSON,
    SUBCATEGORY_GUESSED,
    AssetEntry,
    AssetGroupEntry,
    OrganizationProfile,
    ShippedProduct,
    SoftwareEntry,
)

#: section -> (profile field, row model, most rows the field holds).
ROW_SECTIONS: dict[str, tuple[str, type[BaseModel], int]] = {
    "assets": ("assets_exposure", AssetEntry, 5000),
    "asset_groups": ("asset_groups", AssetGroupEntry, 500),
    # #1495: the organization's software, written as Software entities.
    "software": ("software", SoftwareEntry, 500),
    # #1432: what the organization ships, keyed on the product like the software.
    "shipped_products": ("shipped_products", ShippedProduct, 200),
}
#: Sections keyed on ``source`` + ``external_id`` (the others on the name).
SOURCED_SECTIONS: frozenset[str] = frozenset({"assets", "asset_groups"})
#: Sections where a row of another source with the same name is a second record of the same thing
#: (the canonical asset store merges them, #1178 S3): added beside it, never refused.
MULTI_SOURCE_SECTIONS: frozenset[str] = frozenset({"assets"})
#: Rows one call may carry.
MAX_BATCH = 500
#: Names listed per outcome in an answer.
LISTED = 25
#: Row formats the upsert maps on the server: ``profile`` rows are taken as they are.
ROW_FORMATS: tuple[str, ...] = ("profile", *ROW_MAPPERS)
#: Fields a person may have set on a synced row, kept when the source does not send them.
#: ``owner`` is an asset group's text owner; an asset's is ``asset_owner`` (#5583), a stored legacy ``owner`` upgraded.
_KEPT_FIELDS: tuple[str, ...] = (
    "environment",
    "owner",
    "asset_owner",
    "products",
    "group",
    "description",
    "criticality",
)


@dataclass
class RowPlan:
    """What an upsert or a removal does to one section: the outcome per row and the profile it saves."""

    section: str
    source: str
    added: list[str] = field(default_factory=list)
    updated: list[str] = field(default_factory=list)
    unchanged: list[str] = field(default_factory=list)
    removed: list[str] = field(default_factory=list)
    refused: list[tuple[str, str]] = field(default_factory=list)
    profile: OrganizationProfile | None = None
    #: Asset and group sections since #1543: the validated rows to write and the rows to remove,
    #: by ``(source, external_id)``, applied by the record service (never a profile version).
    writes: list[dict[str, Any]] = field(default_factory=list)
    remove_refs: list[tuple[str, str]] = field(default_factory=list)
    #: The changes of synced records written as a person's (#7561): ``(source, external_id)``, the entry of ``changes``
    #: that lists them, the changes.
    by_person: list[tuple[tuple[str, str], dict[str, Any], dict[str, Any]]] = field(default_factory=list)
    #: The fields each updated record changes, as the preview lists them (#7561).
    changes: list[dict[str, Any]] = field(default_factory=list)

    @property
    def changed(self) -> bool:
        return bool(self.added or self.updated or self.removed)

    def refuse_update(self, ref: tuple[str, str], reason: str) -> None:
        """Move the change of *ref* the record service refused to ``refused``; two records may share a name."""
        refused = next(entry for planned, entry, _changes in self.by_person if planned == ref)
        self.changes = [entry for entry in self.changes if entry is not refused]
        self.updated.remove(refused["row"])
        self.refused.append((refused["row"], reason))

    def as_dict(self) -> dict[str, Any]:
        return {
            "section": self.section,
            "source": self.source,
            "counts": {
                "added": len(self.added),
                "updated": len(self.updated),
                "unchanged": len(self.unchanged),
                "removed": len(self.removed),
                "refused": len(self.refused),
            },
            "added": self.added[:LISTED],
            "updated": self.updated[:LISTED],
            "removed": self.removed[:LISTED],
            **({"changes": self.changes[:LISTED]} if self.changes else {}),
            "refused": [{"row": name, "reason": reason} for name, reason in self.refused[:LISTED]],
        }


class RowError(ValueError):
    """A call that cannot be planned at all (unknown section, hand source, too many rows)."""


def _row_label(raw: Any, index: int) -> str:
    if isinstance(raw, dict):
        for key in ("name", "product", "external_id", "deviceName", "displayName", "id"):
            if raw.get(key):
                return str(raw[key])[:200]
    return f"row {index + 1}"


def _first_error(exc: ValidationError) -> str:
    first = exc.errors()[0]
    where = ".".join(str(part) for part in first.get("loc", ())) or "row"
    return f"{where}: {first.get('msg', 'invalid value')}"


def check_call(section: str, source: str, count: int) -> None:
    """Refuse a call no row of which can be planned (``RowError``)."""
    if section not in ROW_SECTIONS:
        raise RowError(f"section must be one of {', '.join(ROW_SECTIONS)}")
    if section in SOURCED_SECTIONS:
        if not source.strip():
            raise RowError("name the source the rows come from (e.g. intune)")
        if source.strip().lower() in HAND_SOURCES:
            raise RowError(f"{source!r} is the source of rows a person wrote; name the platform the rows come from")
    if count > MAX_BATCH:
        raise RowError(f"at most {MAX_BATCH} rows per call; send the rest in another call")


def map_rows(rows: list[Any], row_format: str, *, include_owner: bool = False) -> list[Any]:
    """*rows* in the profile's shape: the raw objects of a platform mapped, profile rows as they are."""
    if row_format not in ROW_FORMATS:
        raise RowError(f"rows_format must be one of {', '.join(ROW_FORMATS)}")
    mapper = ROW_MAPPERS.get(row_format)
    return mapper(rows, include_owner=include_owner) if mapper else list(rows)


def plan_upsert(profile: OrganizationProfile, section: str, source: str, rows: list[Any]) -> RowPlan:
    """What upserting *rows* from *source* into *section* does (no I/O, *profile* untouched)."""
    source = source.strip().lower()
    check_call(section, source, len(rows))
    attr, model, cap = ROW_SECTIONS[section]
    plan = RowPlan(section=section, source=source)
    draft = profile.model_copy(deep=True)
    current: list[Any] = list(getattr(draft, attr))
    sourced = section in SOURCED_SECTIONS
    name_key = "product" if section in ("software", "shipped_products") else "name"
    by_key = {(r.source, r.external_id): i for i, r in enumerate(current) if sourced and r.external_id}
    by_name = {getattr(r, name_key).casefold(): r for r in current}
    seen: set[Any] = set()
    for index, raw in enumerate(rows):
        label = _row_label(raw, index)
        if not isinstance(raw, dict):
            plan.refused.append((label, "not an object"))
            continue
        data = dict(raw)
        if sourced:
            data["source"] = source
            if not str(data.get("external_id") or "").strip():
                plan.refused.append((label, "external_id is required: the id of the row in the source"))
                continue
        try:
            row = model.model_validate(data)
        except ValidationError as exc:
            plan.refused.append((label, _first_error(exc)))
            continue
        except ValueError as exc:
            plan.refused.append((label, str(exc)))
            continue
        name = getattr(row, name_key)
        key: Any = (source, getattr(row, "external_id", "")) if sourced else name.casefold()
        if key in seen:
            plan.refused.append((name, "sent twice in this call"))
            continue
        seen.add(key)
        if sourced and key in by_key:
            before = current[by_key[key]]
            # A field the source does not send keeps what is stored (a person may have set it).
            kept = {f: getattr(before, f) for f in _KEPT_FIELDS if hasattr(row, f) and f not in data}
            merged = row.model_copy(update=kept)
            if merged == before:
                plan.unchanged.append(name)
            else:
                current[by_key[key]] = merged
                plan.updated.append(name)
            continue
        other = by_name.get(name.casefold())
        if (
            other is not None
            and section in MULTI_SOURCE_SECTIONS
            and (getattr(other, "source", "") != source or source not in HAND_SOURCES)
        ):
            # Another source's record of the same thing: kept beside it, the store merges them. A second
            # row of the same source with its own external_id is another machine named alike (#5617).
            other = None
        if other is not None:
            if not sourced:
                plan.unchanged.append(name)
            else:
                owner = getattr(other, "source", "")
                why = "a person wrote it" if owner in HAND_SOURCES else f"it comes from {owner}"
                plan.refused.append((name, f"a row with this name exists and is kept ({why})"))
            continue
        if len(current) >= cap:
            plan.refused.append((name, f"the profile holds at most {cap} rows here"))
            continue
        current.append(row)
        by_name[name.casefold()] = row
        plan.added.append(name)
    setattr(draft, attr, current)
    plan.profile = draft
    return plan


def plan_remove(profile: OrganizationProfile, section: str, source: str, external_ids: list[str]) -> RowPlan:
    """What removing *source*'s rows *external_ids* from *section* does (assets and asset groups only)."""
    source = source.strip().lower()
    if section not in SOURCED_SECTIONS:
        raise RowError(
            "only assets and asset_groups rows can be removed by source; "
            "change the other sections with update_organization"
        )
    check_call(section, source, len(external_ids))
    attr = ROW_SECTIONS[section][0]
    plan = RowPlan(section=section, source=source)
    draft = profile.model_copy(deep=True)
    wanted = {str(i).strip() for i in external_ids if str(i).strip()}
    kept: list[Any] = []
    for row in getattr(draft, attr):
        if row.source == source and row.external_id in wanted:
            plan.removed.append(row.name)
            wanted.discard(row.external_id)
        else:
            kept.append(row)
    plan.refused.extend((ext, f"no {section} row of source {source} has this external_id") for ext in sorted(wanted))
    setattr(draft, attr, kept)
    plan.profile = draft
    return plan


def name_key(value: Any) -> str:
    """A row name as the record tables index it (``organization_asset_records._key``)."""
    return " ".join(str(value or "").split()).casefold()[:200]


#: Fields a stored record keeps when an agent's row does not send them (a person's edit, a sync's id, its software).
_RECORD_KEPT_FIELDS: tuple[str, ...] = (*_KEPT_FIELDS, "sync_id", "software")

#: Fields an asset or group record requires (no default): a row addressing a stored record by
#: ``source`` + ``external_id`` without them keeps the stored value, so a one-field change
#: (an owner) needs no read of the record first (#5085). A new record still requires them.
_RECORD_REQUIRED_FIELDS: tuple[str, ...] = ("name",)

#: What says where a row comes from, never a change of it.
_PROVENANCE_FIELDS: frozenset[str] = frozenset({"source", "external_id", "sync_id"})
#: How a value was found, by the field it explains: gone when the row sends another value of that field.
_FOUND_BY: dict[str, tuple[str, ...]] = {
    "criticality": (CRITICALITY_DERIVED,),
    "subcategory": (SUBCATEGORY_GUESSED, SERVER_FROM_OS),
}

#: The fields that say how a value was found or who set it, never sent as a change.
_MARKS: frozenset[str] = frozenset({CRITICALITY_DERIVED, SUBCATEGORY_GUESSED, SERVER_FROM_OS, SET_BY_PERSON})


@dataclass(frozen=True)
class PersonWrites:
    """How an agent's change of a synced asset is written as the administrator's it acts for (#7561)."""

    #: The fields a person may set on a synced row (``platform_import.person_fields``).
    fields: frozenset[str]
    #: ``(ref, stored row, changes)`` -> the row the change leaves.
    row: Callable[[tuple[str, str], Mapping[str, Any], Mapping[str, Any]], dict[str, Any]]
    #: The tags an agent wrote as the source's (``asset_records.agent_tags``): sent again, they become a person's.
    agent_tags: Mapping[tuple[str, str], Collection[str]] = field(default_factory=dict)


def _differs(before: Mapping[str, Any], after: Mapping[str, Any]) -> list[str]:
    """The fields *after* changes; a field a later release added is absent of an older record, and changes nothing."""
    return sorted(
        k
        for k in {*before, *after} - _PROVENANCE_FIELDS
        if before.get(k) != after.get(k) and not (k not in before and not after.get(k))
    )


def _over(base: Mapping[str, Any], sent: Mapping[str, Any]) -> dict[str, Any]:
    """*base* with the fields *sent*: one left out stays, one sent empty is emptied."""
    row = {**base, **sent}
    for name, marks in _FOUND_BY.items():
        if name in sent and sent[name] != base.get(name):
            for mark in marks:
                if mark not in sent:
                    row.pop(mark, None)
    return row


def plan_record_upsert(
    section: str,
    source: str,
    rows: list[Any],
    *,
    validate: Callable[[dict[str, Any]], dict[str, Any]],
    stored: Mapping[tuple[str, str], Mapping[str, Any]],
    names: Mapping[str, str],
    partial: bool = True,
    person: PersonWrites | None = None,
) -> RowPlan:
    """What upserting *rows* of *source* into the asset or group records does (no I/O, #1543).

    *partial* (#7561): a row over a stored record changes only the fields it sends; False for the raw objects of a
    platform mapped on the server, whose empty fields say the platform has no value. With *person*, a row that
    changes only fields a person may set on a record a sync owns goes to ``by_person``, kept by the next sync;
    every other row is its source's, as a sync would write it.

    *stored* holds the records the rows address, by ``(source, external_id)``,
    as the record service answers them; *names* the name key of every other
    record a new row's name would clash with, mapped to its source (for
    assets, the rows of *source* only: another source's record of the same
    thing is merged by the store). *validate* is the record service's
    validation, so a row equal to its record is reported unchanged and
    nothing is written for it. No cap: the tables hold what the profile could not.
    """
    source = source.strip().lower()
    if section not in SOURCED_SECTIONS:
        raise RowError("only assets and asset_groups rows are records")
    check_call(section, source, len(rows))
    plan = RowPlan(section=section, source=source)
    taken = dict(names)
    seen: set[tuple[str, str]] = set()
    for index, raw in enumerate(rows):
        label = _row_label(raw, index)
        if not isinstance(raw, dict):
            plan.refused.append((label, "not an object"))
            continue
        external_id = str(raw.get("external_id") or "").strip()
        if not external_id:
            plan.refused.append((label, "external_id is required: the id of the row in the source"))
            continue
        ref = (source, external_id)
        before = stored.get(ref)
        # Only a write of a person fills ``set_by_person`` (#7355): a caller that sends a whole record back never does.
        sent = {k: v for k, v in raw.items() if k != SET_BY_PERSON}
        where = {"source": source, "external_id": external_id}
        own: dict[str, Any] = {}
        asked: list[str] = []
        synced = False
        try:
            if before is None:
                value = validate({**sent, **where})
            else:
                # The source's own row: what a person set on it is put back by the record service.
                own = person_values.as_sent(before) if section == "assets" else dict(before)
                synced = partial and bool(before.get("sync_id"))
                if synced:
                    # A field sent back as it is stored is no change: a person's level never becomes the source's.
                    wanted = validate({**_over(before, sent), **where})
                    asked = [k for k in _differs(validate(dict(before)), wanted) if k not in _MARKS]
                    if "tags" in sent and person is not None and person.agent_tags.get(ref):
                        asked = sorted({*asked, "tags"})
                    sent = {k: wanted.get(k, sent.get(k)) for k in asked}
                if partial:
                    value = validate({**_over(own, sent), **where})
                else:
                    # A field the source does not send keeps what is stored (a person may have set it),
                    # and so does a required field the row leaves out (#5085).
                    kept = (*_RECORD_KEPT_FIELDS, *_RECORD_REQUIRED_FIELDS)
                    value = validate({**{f: own[f] for f in kept if f in own}, **sent, **where})
        except ValueError as exc:
            plan.refused.append((label, str(exc)))
            continue
        name = str(value.get("name") or label)
        if ref in seen:
            plan.refused.append((name, "sent twice in this call"))
            continue
        seen.add(ref)
        if before is not None:
            if synced and person is not None and asked and person.fields.issuperset(asked):
                _plan_person_change(plan, ref, before, sent, person)
                continue
            fields = _differs(own, value)
            if not fields:
                plan.unchanged.append(name)
                continue
            plan.updated.append(name)
            plan.writes.append(value)
            entry: dict[str, Any] = {"row": name, "fields": fields}
            if synced:
                entry["until"] = "the next sync of its source, which writes its own values over them"
            plan.changes.append(entry)
            continue
        owner = taken.get(name_key(name))
        if owner is not None and (section != "assets" or source in HAND_SOURCES):
            # #5617: an asset row of a source is keyed by (source, external_id): a second machine of the
            # source named alike is added. A hand-written asset and any group keep one row per name.
            why = "a person wrote it" if owner in HAND_SOURCES else f"it comes from {owner}"
            plan.refused.append((name, f"a row with this name exists and is kept ({why})"))
            continue
        taken[name_key(name)] = source
        plan.added.append(name)
        plan.writes.append(value)
    return plan


def _plan_person_change(
    plan: RowPlan,
    ref: tuple[str, str],
    before: Mapping[str, Any],
    changes: dict[str, Any],
    person: PersonWrites,
) -> None:
    """Plan *changes* of the synced record *before* as a person's (#7561)."""
    name = str(before.get("name") or ref[1])
    try:
        after = person.row(ref, before, changes)
    except ValueError as exc:
        plan.refused.append((name, str(exc)))
        return
    held, holds = before.get(SET_BY_PERSON) or {}, after.get(SET_BY_PERSON) or {}
    fields = [k for k in sorted(changes) if before.get(k) != after.get(k) or held.get(k) != holds.get(k)]
    if not fields:
        plan.refused.append((name, f"its source sends {', '.join(sorted(changes))}, which stays as sent"))
        return
    plan.updated.append(name)
    entry: dict[str, Any] = {"row": name, "fields": fields}
    # A tag the source sends stays, and the order of sources decides which level applies (#7355).
    applies = {k: after.get(k) for k, v in changes.items() if (after.get(k) or None) != (v or None)}
    if applies:
        entry["applies"] = applies
    plan.changes.append(entry)
    plan.by_person.append((ref, entry, changes))


def plan_record_remove(
    section: str, source: str, external_ids: list[str], *, stored: Mapping[tuple[str, str], Mapping[str, Any]]
) -> RowPlan:
    """What removing *source*'s records *external_ids* does (no I/O, #1543): *stored* as for an upsert."""
    source = source.strip().lower()
    if section not in SOURCED_SECTIONS:
        raise RowError(
            "only assets and asset_groups rows can be removed by source; "
            "change the other sections with update_organization"
        )
    check_call(section, source, len(external_ids))
    plan = RowPlan(section=section, source=source)
    for external_id in dict.fromkeys(str(i).strip() for i in external_ids if str(i).strip()):
        before = stored.get((source, external_id))
        if before is None:
            plan.refused.append((external_id, f"no {section} row of source {source} has this external_id"))
            continue
        plan.removed.append(str(before.get("name") or external_id))
        plan.remove_refs.append((source, external_id))
    return plan


#: Sections whose rows are Software entities of the asset store since #1495.
SOFTWARE_SECTIONS: frozenset[str] = frozenset({"software"})


def software_key(vendor: Any, product: Any) -> tuple[str, str]:
    """A software key as ``organization_software`` indexes it (case-folded vendor and product)."""
    return name_key(vendor), name_key(product)


def plan_software_upsert(source: str, rows: list[Any], *, existing: set[tuple[str, str]]) -> RowPlan:
    """What upserting *rows* into the organization's Software entities does (no I/O, #1495).

    A row is ``{product, vendor, cpe, version}``. A software whose vendor and product
    already exist is reported unchanged and never overwritten (its sources, or the
    administrator, own it); a new one is planned in ``writes`` as a hand-typed
    software (``origin`` ``manual``) the caller creates. *existing* holds the keys
    of the stored software (:func:`software_key`).
    """
    source = source.strip().lower()
    check_call("software", source, len(rows))
    plan = RowPlan(section="software", source=source)
    seen: set[tuple[str, str]] = set()
    for index, raw in enumerate(rows):
        label = _row_label(raw, index)
        if not isinstance(raw, dict):
            plan.refused.append((label, "not an object"))
            continue
        try:
            row = SoftwareEntry.model_validate(raw)
        except ValidationError as exc:
            plan.refused.append((label, _first_error(exc)))
            continue
        except ValueError as exc:
            plan.refused.append((label, str(exc)))
            continue
        key = software_key(row.vendor, row.product)
        if key in seen:
            plan.refused.append((row.product, "sent twice in this call"))
            continue
        seen.add(key)
        if key in existing:
            plan.unchanged.append(row.product)
            continue
        plan.added.append(row.product)
        plan.writes.append({"vendor": row.vendor, "product": row.product, "cpe": row.cpe, "version": row.version})
    return plan


def basis(plan: RowPlan, agent_name: str) -> str:
    """The provenance a saved row change keeps: what changed, from where, by which agent."""
    counts = f"{len(plan.added)} added, {len(plan.updated)} updated, {len(plan.removed)} removed"
    return f"rows of {plan.source or 'agent'} by agent {agent_name or 'unknown'}: {counts}"[:500]
