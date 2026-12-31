# SPDX-License-Identifier: Apache-2.0

"""Import one section of the organization profile from one connected platform (#11780).

The no-model path of Settings > Organization: the administrator picks a
section (assets, asset groups, software, primary assets, PIRs),
a source able to feed it, the filters that source supports, and gets a
preview before anything is written: the source's own count of matching
entities, then what the profile would gain (new, updated, unchanged,
skipped) with a sample of rows. Applying saves the next version.

No source is named here (#6761): ``source_catalog`` declares what each one
feeds and the filters it takes, and ``connectors.registry`` answers its
reader.

Rules:

- read with the administrator's own token (``user_creds``), never another;
- a platform not connected or not readable is reported with the reason,
  never guessed, and never assumed installed;
- rows a person typed (``source`` ``manual``, ``csv`` or ``api`` on an asset,
  no platform id on an AI system or a primary asset) are never overwritten: an
  imported row with the same name is skipped and counted;
- an imported row carries ``source=<platform>`` and ``external_id``; a re-run
  with the same source updates its own rows only (matched by both);
- no model call.

Asset groups go to ``asset_groups``.
"""

from __future__ import annotations

import logging
import re
import uuid
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.failures import failure
from app.core.utils import format_exception_message
from app.services import sensor_activity
from app.services.inventory import asset_retention, person_values
from app.services.inventory.connectors.reading import FilterOptions as FilterOptions
from app.services.inventory.connectors.reading import ReadResult as ReadResult
from app.services.inventory.connectors.reading import SourceStatus as SourceStatus
from app.services.inventory.connectors.registry import reader_of
from app.services.inventory.source_catalog import INVENTORY_SOURCES, sources_of
from app.services.organization.profile import OrganizationProfile

logger = logging.getLogger(__name__)

#: section -> the profile field it writes.
SECTION_FIELD: dict[str, str] = {
    "assets": "assets_exposure",
    "asset_groups": "asset_groups",
    "software": "software",
    "primary_assets": "primary_assets",
    "pirs": "pir_ids",
}
#: section -> the sources that can feed it, in the order the dialog lists them.
SECTION_SOURCES: dict[str, tuple[str, ...]] = {section: sources_of(section) for section in SECTION_FIELD}
#: (section, source) -> the filters that source supports for that section, in the order the dialog shows them.
SOURCE_FILTERS: dict[tuple[str, str], tuple[str, ...]] = {
    (section, entry.key): filters for entry in INVENTORY_SOURCES for section, filters in entry.sections.items()
}
#: Rows of the preview sample.
SAMPLE_SIZE = 20


@dataclass
class ImportPlan:
    """The preview of an import: counts, the sample, and the profile it would save."""

    section: str
    source: str
    source_total: int | None
    read: int
    new: list[str] = field(default_factory=list)
    updated: list[str] = field(default_factory=list)
    unchanged: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    #: Rows a previous import from this source wrote that this read no longer returns (left the source or the filters).
    gone: list[str] = field(default_factory=list)
    #: True when the administrator chose to remove the ``gone`` rows (default: they are kept).
    remove_gone: bool = False
    #: ``gone`` rows a sync kept because another writer wrote them (#1473): only its own rows go.
    gone_kept: list[str] = field(default_factory=list)
    #: #6723: the external ids of the kept asset records the sync wrote itself and this complete read no longer
    #: returns, not marked yet; and the marked ones this read returns. Written by :func:`apply_record_import`.
    missing: list[str] = field(default_factory=list)
    returned: list[str] = field(default_factory=list)
    #: How many records :func:`apply_record_import` newly marked, what the run says.
    newly_missing: int = 0
    #: Rows the source returned that the sync excludes (its ``excluded_external_ids``, #1134).
    excluded: list[str] = field(default_factory=list)
    #: Stored rows of an excluded id, removed by this plan whatever ``remove_gone`` says.
    excluded_removed: list[str] = field(default_factory=list)
    #: Stored rows of a superseded layer (#1591: primary assets an older build imported from OpenCRQ supporting
    #: assets), removed by this plan whatever ``remove_gone`` says.
    superseded: list[str] = field(default_factory=list)
    #: The sync writing the plan, stamped as ``sync_id`` on its rows (empty: a one-off import).
    sync_id: str = ""
    #: Rows that took the batch type (no category in the source).
    batch_typed: int = 0
    sample: list[dict[str, Any]] = field(default_factory=list)
    truncated: bool = False
    error: str | None = None
    profile: OrganizationProfile | None = None
    #: Software per device an endpoint source read (#1251); written by :func:`store_endpoint_software`.
    software: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    software_rows: int = 0
    #: Devices whose software read failed: :func:`store_endpoint_software` keeps their stored software.
    software_unread: set[str] = field(default_factory=set)
    #: #6836: the names of the first ``SAMPLE_SIZE`` of them, said on the run beside their count.
    software_unread_names: list[str] = field(default_factory=list)
    #: Why the software read failed for those devices (empty: every read answered).
    software_error: str = ""
    #: Name and identity key per repository id; dependencies matched to OpenCTI after the save.
    repositories: dict[str, dict[str, str]] = field(default_factory=dict)
    #: Assets and asset groups since #1543: the organization whose records the plan was made on. Applied
    #: by :func:`apply_record_import` as row writes (``writes``) and removals (``remove_refs``) by
    #: ``(source, external_id)``, never a profile version; ``profile`` stays ``None``.
    organization_id: uuid.UUID | None = None
    writes: list[dict[str, Any]] = field(default_factory=list)
    remove_refs: list[tuple[str, str]] = field(default_factory=list)
    #: Group memberships the source answered (#1556), written by :func:`apply_record_import`.
    members: dict[str, list[str]] = field(default_factory=dict)
    members_source: str = ""
    #: #5083: the repositories the code source's filters leave out, as :class:`ReadResult` reads them.
    left_out: dict[str, str] = field(default_factory=dict)
    #: #6609: the OS families (``macOS``) of the devices whose ``os_version`` this plan writes or changes.
    os_changed: set[str] = field(default_factory=set)
    #: #7459: the rows of assets removed as unseen that their source still lists with no newer date: left out.
    still_unseen: list[str] = field(default_factory=list)
    #: The removed records a complete read listed again, and those it no longer lists, by external id.
    removals_listed: list[str] = field(default_factory=list)
    removals_unlisted: list[str] = field(default_factory=list)

    @property
    def on_records(self) -> bool:
        return self.organization_id is not None

    @property
    def has_writes(self) -> bool:
        """A record plan that writes, marks or removes at least one row, or re-reads group memberships."""
        noted = self.removals_listed or self.removals_unlisted
        return bool(self.writes or self.remove_refs or self.members or self.missing or self.returned or noted)

    def as_dict(self) -> dict[str, Any]:
        return {
            "section": self.section,
            "source": self.source,
            "source_total": self.source_total,
            "read": self.read,
            "counts": {
                "new": len(self.new),
                "updated": len(self.updated),
                "unchanged": len(self.unchanged),
                "skipped": len(self.skipped),
                "gone": len(self.gone),
                "excluded": len(self.excluded),
            },
            "new": self.new[:SAMPLE_SIZE],
            "updated": self.updated[:SAMPLE_SIZE],
            "skipped": self.skipped[:SAMPLE_SIZE],
            "gone": self.gone[:SAMPLE_SIZE],
            "gone_kept": self.gone_kept[:SAMPLE_SIZE],
            "superseded": self.superseded[:SAMPLE_SIZE],
            "excluded": self.excluded[:SAMPLE_SIZE],
            "remove_gone": self.remove_gone,
            "batch_typed": self.batch_typed,
            "software_rows": self.software_rows,
            "software_unread": len(self.software_unread),
            "software_error": self.software_error or None,
            "sample": self.sample,
            "truncated": self.truncated,
            "error": self.error,
            "error_reason": readable_error(self.source, self.error),
        }


# ── Mapping (no I/O) ──────────────────────────────────────────────────


_HTTP_STATUS = re.compile(r"HTTP (\d{3})")
_EXCEPTION_NAME = re.compile(r"[A-Z][A-Za-z]+(Error|Exception|Timeout)")


def readable_error(source: str, error: str | None) -> str | None:
    """The reason a preview shows under "could not be read" (#1556, UX round 1 B1), or ``None``.

    Only the forms the readers write themselves are answered: a refused read naming the permission,
    an integration not connected or without a credential, an HTTP status, a timeout or an exception
    name, each worded with the source's label. Any other text (a platform's own error body) is never
    shown, as before.
    """
    if not error:
        return None
    from app.services.inventory.connectors.groups import LABELS as GROUP_LABELS
    from app.services.inventory.sources import DISPLAY_NAMES

    label = GROUP_LABELS.get(source) or DISPLAY_NAMES.get(source) or source
    rest = error.strip()
    for prefix in (f"{source}:", f"{label}:", f"{DISPLAY_NAMES.get(source, source)}:"):
        if rest.startswith(prefix):
            rest = rest[len(prefix) :].strip()
            break
    if "refused the" in rest and rest.startswith((label, DISPLAY_NAMES.get(source, label))):
        return rest if rest.endswith(".") else f"{rest}."
    if " cannot feed " in rest and ":" in rest:
        # The pointer of refused_section_message (#1774), worded with the source's label.
        why = rest.split(":", 1)[1].strip().replace(f" of {source} ", f" of {label} ")
        return f"{label} cannot feed this section: {why}."
    if rest.startswith("no ") and "integration" in rest:
        return f"{rest[0].upper()}{rest[1:]}."
    if status := _HTTP_STATUS.fullmatch(rest):
        return f"{label} answered with HTTP status {status.group(1)}."
    if "Timeout" in rest and _EXCEPTION_NAME.fullmatch(rest):
        return f"{label} did not answer in time."
    if _EXCEPTION_NAME.fullmatch(rest) or rest == "no answer":
        return f"{label} could not be reached."
    return None


def refused_section_message(source: str, section: str) -> str:
    """Why *source* cannot feed *section*, and where its data comes in instead (harness gap x12-02, #1774).

    An endpoint or code source's software arrives with its Assets import (each device's or
    repository's software is stored on its asset and read in the CTEM Inventory Software tab).
    """
    from app.services.inventory.asset_store import ENDPOINT_SOFTWARE_FORMATS

    if section == "software" and source in ENDPOINT_SOFTWARE_FORMATS:
        return (
            f"{source} cannot feed {section}: its software comes with the Assets import of {source} "
            "(each device or repository keeps its software, read in the CTEM Inventory Software tab)"
        )
    feeds = [name for name, sources in SECTION_SOURCES.items() if source in sources]
    return f"{source} cannot feed {section}" + (f": it feeds {', '.join(feeds)}" if feeds else "")


# ── Merge (no I/O) ────────────────────────────────────────────────────


#: section -> (profile field, the row's name attribute, most rows the field holds, the fields a person may
#: set on a synced row that the source does not send: kept across runs as local enrichment, #1134).
SOURCED_FIELDS: dict[str, tuple[str, str, int, tuple[str, ...]]] = {
    # sensor_active_at: a silent sensor's last known activity is kept until its activity is proven (#5617, #7319).
    "assets": (
        "assets_exposure",
        "name",
        5000,
        ("environment", "asset_owner", "products", "group", "description", "sensor_active_at"),
    ),
    "asset_groups": ("asset_groups", "name", 500, ("environment", "owner", "products", "description")),
    "primary_assets": ("primary_assets", "name", 200, ("owner", "business_service", "asset_names")),
}
#: Fields a person may set on a synced row although its source can send them (#7355): what the person typed is kept
#: beside the source's value (``person_values``), and the precedence of the asset store picks the one that applies.
_SHARED_WITH_PERSON: dict[str, tuple[str, ...]] = {"assets": ("criticality", "tags")}
#: Fields kept across syncs that no person types.
_KEPT_BY_THE_SYNC: frozenset[str] = frozenset({"sensor_active_at"})


def person_fields(section: str) -> tuple[str, ...]:
    """The fields a person may set on a synced row of *section*: the one list of the form, the bulk edit and the API."""
    local = tuple(f for f in SOURCED_FIELDS[section][3] if f not in _KEPT_BY_THE_SYNC)
    return (*local, *_SHARED_WITH_PERSON.get(section, ()))


#: Sections where a row of another source with the same name is a second record of the same thing:
#: added beside it, never skipped; the canonical asset store merges the records (#1178, S3).
MULTI_SOURCE_SECTIONS: frozenset[str] = frozenset({"assets"})
#: Fields kept from the stored row whatever the source sends: the source never owns them.
_ALWAYS_LOCAL: frozenset[str] = frozenset({"business_service", "asset_names"})


def _unread_names(read: ReadResult) -> list[str]:
    """#6836: the names of the rows whose software read failed, ``SAMPLE_SIZE`` at most, in name order."""
    if not read.software_unread:
        return []
    return sorted(r.name for r in read.rows if r.external_id in read.software_unread)[:SAMPLE_SIZE]


def plan_import(
    profile: OrganizationProfile,
    section: str,
    source: str,
    read: ReadResult,
    *,
    remove_gone: bool = False,
    excluded_ids: list[str] | None = None,
    sync_id: str = "",
) -> ImportPlan:
    """What importing *read* into *section* would do to *profile* (no I/O, *profile* untouched).

    Every list section is keyed on ``source`` + ``external_id`` (#1134). Rows
    this source wrote before that the read no longer returns are listed in
    ``gone``; they are removed when *remove_gone* (a sync's default since
    #1134). A truncated or failed read never removes anything: the rows past
    the cut are not known to be gone. A row whose id is in *excluded_ids* (the
    sync's exclusion list) is neither added nor kept.
    """
    plan = ImportPlan(
        section=section,
        source=source,
        source_total=read.total,
        read=len(read.rows),
        truncated=read.truncated,
        error=read.error,
        remove_gone=remove_gone and not read.truncated and not read.error,
        batch_typed=read.batch_typed,
        sync_id=sync_id[:64],
        software=read.software,
        software_rows=read.software_rows,
        software_unread=read.software_unread,
        software_unread_names=_unread_names(read),
        software_error=read.software_error,
        repositories=read.repositories,
    )
    draft = profile.model_copy(deep=True)
    if section in SOURCED_FIELDS and read.superseded and not read.error:
        _drop_superseded(draft, section, source, read.superseded, plan)
    if section in SOURCED_FIELDS:
        _merge_sourced(
            draft,
            section,
            read.rows,
            source,
            plan,
            {str(i) for i in excluded_ids or [] if str(i)},
            read.update_only,
        )
    elif section == "pirs":
        _merge_pirs(draft, read.rows, plan)
    plan.sample = [
        row.model_dump(mode="json") if hasattr(row, "model_dump") else row for row in read.rows[:SAMPLE_SIZE]
    ]
    plan.profile = draft
    return plan


def _drop_superseded(
    draft: OrganizationProfile, section: str, source: str, superseded: set[str], plan: ImportPlan
) -> None:
    """Remove the rows of *source* keyed on a *superseded* id (#1591), listed in ``superseded`` of the plan.

    A typed row merely linked to such an id (``source`` manual) is not a row of
    *source* and stays.
    """
    attr, name_key, _cap, _local = SOURCED_FIELDS[section]
    current: list[Any] = list(getattr(draft, attr))
    dropped = [r for r in current if r.source == source and r.external_id and r.external_id in superseded]
    if not dropped:
        return
    plan.superseded = [getattr(r, name_key) for r in dropped]
    gone = {id(r) for r in dropped}
    setattr(draft, attr, [r for r in current if id(r) not in gone])


def _kept_silence(section: str, source: str, before: Any, row: Any) -> dict[str, str]:
    """The sensor state a profile row keeps from its stored one (#7319), as :func:`plan_record_import` does."""
    if section != "assets" or before.sensor_status != sensor_activity.SILENT:
        return {}
    return sensor_activity.kept_silence(source, before.model_dump(mode="json"), row.model_dump(mode="json"))


def _merge_sourced(
    draft: OrganizationProfile,
    section: str,
    rows: list[Any],
    source: str,
    plan: ImportPlan,
    excluded: set[str],
    update_only: list[Any] | None = None,
) -> None:
    """Merge *rows* of *source* into a list section keyed on ``source`` + ``external_id`` (#1134).

    A row of this source updates its stored row, the local enrichment fields
    (:data:`SOURCED_FIELDS`) kept when the source sends none; a new row named
    like a row a person, an agent or another source wrote is skipped (never
    overwritten), except an asset: a row of another source named alike is a
    second record of the same thing, added beside it for the canonical asset
    store to merge by identity (#1178, S3); a row of the sync's exclusion list
    is left out, and so is its stored copy.
    """
    attr, name_key, cap, local = SOURCED_FIELDS[section]
    current: list[Any] = list(getattr(draft, attr))
    others: list[Any] = []
    by_key = {(r.source, r.external_id): i for i, r in enumerate(current) if r.external_id}
    multi = section in MULTI_SOURCE_SECTIONS
    names = {getattr(r, name_key).casefold() for r in current if not multi or r.source == source}
    stamp = {"sync_id": plan.sync_id} if plan.sync_id else {}
    read_ids: set[str] = set()
    for row in update_only or []:
        # #4186: an archived repository the filters leave out updates its stored row, never adds one.
        read_ids.add(row.external_id)
        index = by_key.get((source, row.external_id))
        if index is None or row.external_id in excluded:
            continue
        before = current[index]
        kept = {
            f: getattr(before, f) for f in local if f in _ALWAYS_LOCAL or (not getattr(row, f) and getattr(before, f))
        }
        kept |= _kept_silence(section, source, before, row)
        merged = row.model_copy(update={**kept, "sync_id": plan.sync_id or before.sync_id})
        if merged == before:
            plan.unchanged.append(getattr(row, name_key))
        else:
            current[index] = merged
            plan.updated.append(getattr(row, name_key))
    for row in rows:
        name = getattr(row, name_key)
        read_ids.add(row.external_id)
        if row.external_id in excluded:
            plan.excluded.append(name)
            continue
        index = by_key.get((source, row.external_id))
        if index is not None:
            before = current[index]
            kept = {
                f: getattr(before, f)
                for f in local
                if f in _ALWAYS_LOCAL or (not getattr(row, f) and getattr(before, f))
            }
            kept |= _kept_silence(section, source, before, row)
            merged = row.model_copy(update={**kept, "sync_id": plan.sync_id or before.sync_id})
            if merged == before:
                plan.unchanged.append(name)
            else:
                current[index] = merged
                plan.updated.append(name)
            continue
        if name.casefold() in names and not (multi and row.external_id):
            # #5617: a sourced asset row is keyed by (source, external_id), never by its name.
            plan.skipped.append(name)
            continue
        current.append(row.model_copy(update=stamp))
        names.add(name.casefold())
        plan.new.append(name)
    dropped: set[int] = set()
    if excluded:
        stored = [r for r in current if r.source == source and r.external_id in excluded]
        plan.excluded_removed = [getattr(r, name_key) for r in stored]
        dropped |= {id(r) for r in stored}
    if not plan.truncated and not plan.error:
        gone = [
            r
            for r in current
            if r.source == source and r.external_id and r.external_id not in read_ids and id(r) not in dropped
        ]
        plan.gone = [getattr(r, name_key) for r in gone]
        if plan.remove_gone:
            # A sync removes only the rows it wrote itself (#1473): a row another
            # writer keyed on this source (a reconcile pull, a one-off import, a
            # row read as a platform row) is reported gone and kept.
            owned = [r for r in gone if not plan.sync_id or r.sync_id == plan.sync_id]
            plan.gone_kept = [getattr(r, name_key) for r in gone if id(r) not in {id(o) for o in owned}]
            dropped |= {id(r) for r in owned}
    if dropped:
        current = [r for r in current if id(r) not in dropped]
    setattr(draft, attr, (others + current)[:cap])


#: Sections whose rows are asset records since #1543 (planned and written by ``(source, external_id)``).
RECORD_SECTIONS: frozenset[str] = frozenset({"assets", "asset_groups"})


@dataclass
class StoredRow:
    """A stored record of the import's source, as :func:`plan_record_import` needs it."""

    external_id: str
    name: str
    sync_id: str = ""


def _note_os_change(plan: ImportPlan, row: dict[str, Any], before: dict[str, Any] | None) -> None:
    """#6609: keep in *plan* the OS family of *row* when its ``os_version`` is new or differs from *before*."""
    from app.services.ctem.assets.primary_assets import device_platform

    version = str(row.get("os_version") or "").strip()
    if version and version != str((before or {}).get("os_version") or "").strip():
        family = device_platform(str(row.get("os_family") or ""))
        if family:
            plan.os_changed.add(family)


def plan_record_import(
    section: str,
    source: str,
    read: ReadResult,
    *,
    validate: Any,
    stored: dict[tuple[str, str], dict[str, Any]],
    names: dict[str, str],
    source_rows: list[StoredRow],
    remove_gone: bool = False,
    excluded_ids: list[str] | None = None,
    sync_id: str = "",
    organization_id: uuid.UUID,
    marked: Collection[str] = (),
    precedence: Mapping[str, Sequence[str]] | None = None,
    removals: Mapping[str, Any] | None = None,
) -> ImportPlan:
    """What importing *read* into the asset or group records does (no I/O, #1543).

    The merge rules of :func:`_merge_sourced`, against the records instead of
    the profile: *stored* holds the records the read rows address, by
    ``(source, external_id)``, as profile rows; *names* the name keys a new row
    would clash with (for assets, the records of *source* only); *source_rows*
    every record of *source* (read only when gone rows can be known: a
    complete read, or a sync's exclusion list). *validate* is the record
    service's validation, so a row equal to its record is ``unchanged`` and
    never written. No cap: the tables hold what the profile could not.

    #6723: *marked* holds the external ids of the records already marked as no longer returned. A complete read of a
    sync marks the asset records it wrote itself and keeps; any read that returns a marked record clears it.

    #7459: *removals* holds the records of *source* removed as unseen, by external id. One listed with no newer date
    is left out (``still_unseen``); a complete read says which ones the source no longer lists.
    """
    from app.services.inventory.rows import name_key

    plan = ImportPlan(
        section=section,
        source=source,
        source_total=read.total,
        read=len(read.rows),
        truncated=read.truncated,
        error=read.error,
        remove_gone=remove_gone and not read.truncated and not read.error,
        batch_typed=read.batch_typed,
        sync_id=sync_id[:64],
        software=read.software,
        software_rows=read.software_rows,
        software_unread=read.software_unread,
        software_unread_names=_unread_names(read),
        software_error=read.software_error,
        repositories=read.repositories,
        organization_id=organization_id,
        members={} if read.error else read.members,
        members_source=read.members_source,
        left_out={} if read.error else dict(read.left_out),
    )
    excluded = {str(i) for i in excluded_ids or [] if str(i)}
    _attr, name_attr, _cap, local = SOURCED_FIELDS[section]
    taken = dict(names)
    read_ids: set[str] = set()
    seen: set[str] = set()
    for row, only_update in [(r, False) for r in read.rows] + [(r, True) for r in read.update_only]:
        value = row.model_dump(mode="json") if hasattr(row, "model_dump") else dict(row)
        name = str(value.get(name_attr) or "")
        external_id = str(value.get("external_id") or "")
        read_ids.add(external_id)
        if external_id in excluded:
            if not only_update:
                plan.excluded.append(name)
            continue
        if external_id in seen:
            continue  # a source answering one id twice: the first row counts, as in the profile merge
        seen.add(external_id)
        before = stored.get((source, external_id))
        if before is None and only_update:
            continue  # #4186: an archived repository the filters leave out is never added, only updated
        if before is not None:
            kept = {f: before.get(f) for f in local if f in _ALWAYS_LOCAL or (not value.get(f) and before.get(f))}
            if section == "assets":
                kept |= sensor_activity.kept_silence(source, before, value)
            incoming = {**value, **kept, "sync_id": plan.sync_id or before.get("sync_id") or ""}
            merged = validate(person_values.keep(before, incoming, precedence) if section == "assets" else incoming)
            if merged == before:
                plan.unchanged.append(name)
            else:
                plan.writes.append(merged)
                plan.updated.append(name)
                _note_os_change(plan, merged, before)
            continue
        removal = (removals or {}).get(external_id)
        if removal is not None and removal.blocks and not asset_retention.is_newer(value.get("last_seen"), removal):
            plan.still_unseen.append(name)
            continue
        if name_key(name) in taken and not (section in MULTI_SOURCE_SECTIONS and external_id):
            # #5617: an asset row of a source carries its own id: two machines of one source named
            # alike (same model, OS-derived name) are two records, never one skipped. Groups keep one per name.
            plan.skipped.append(name)
            continue
        taken[name_key(name)] = source
        plan.writes.append(validate({**value, **({"sync_id": plan.sync_id} if plan.sync_id else {})}))
        plan.new.append(name)
        _note_os_change(plan, plan.writes[-1], None)
    dropped: set[str] = set()
    if excluded:
        gone_excluded = [r for r in source_rows if r.external_id in excluded]
        plan.excluded_removed = [r.name for r in gone_excluded]
        dropped = {r.external_id for r in gone_excluded}
    if not plan.truncated and not plan.error:
        gone = [r for r in source_rows if r.external_id not in read_ids and r.external_id not in dropped]
        plan.gone = [r.name for r in gone]
        if section == "assets" and plan.sync_id and not plan.remove_gone:
            # #6723: only the records this sync wrote: another sync of the source, an import or a person keeps its own.
            plan.missing = sorted(
                r.external_id for r in gone if r.sync_id == plan.sync_id and r.external_id not in marked
            )
        if plan.remove_gone:
            # A sync removes only the rows it wrote itself (#1473), as the profile merge does.
            owned = [r for r in gone if not plan.sync_id or r.sync_id == plan.sync_id]
            owned_ids = {r.external_id for r in owned}
            plan.gone_kept = [r.name for r in gone if r.external_id not in owned_ids]
            dropped |= owned_ids
        for external_id, removal in sorted((removals or {}).items()):
            if external_id in read_ids:
                if removal.gone_at is not None:
                    plan.removals_listed.append(external_id)
            elif removal.sync_id in ("", plan.sync_id) and (removal.gone_at is None or not removal.kept):
                plan.removals_unlisted.append(external_id)
    plan.remove_refs = [(source, e) for e in sorted(dropped)]
    if not plan.error:
        plan.returned = sorted((read_ids & set(marked)) - dropped)
    plan.sample = [
        row.model_dump(mode="json") if hasattr(row, "model_dump") else row for row in read.rows[:SAMPLE_SIZE]
    ]
    return plan


def _merge_pirs(draft: OrganizationProfile, rows: list[dict[str, str]], plan: ImportPlan) -> None:
    ids = list(draft.pir_ids)
    names = dict(draft.pir_names)
    for row in rows:
        if row["id"] in ids:
            if row["name"] != row["id"] and not names.get(row["id"]):
                names[row["id"]] = row["name"][:300]
                plan.updated.append(row["name"])
            else:
                plan.unchanged.append(row["name"])
            continue
        ids.append(row["id"])
        if row["name"] != row["id"]:
            names[row["id"]] = row["name"][:300]
        plan.new.append(row["name"])
    draft.pir_ids = ids[:100]
    draft.pir_names = {k: v for k, v in names.items() if k in draft.pir_ids}


# ── Sources (I/O) ─────────────────────────────────────────────────────


async def source_statuses(db: AsyncSession, *, user_id: uuid.UUID) -> dict[str, SourceStatus]:
    """Whether each platform is connected for this administrator (no platform is assumed installed)."""
    statuses: dict[str, SourceStatus] = {}
    for entry in INVENTORY_SOURCES:
        source = entry.key
        try:
            statuses[source] = await reader_of(source).status(db, str(user_id), source)
        except Exception as exc:  # one source never hides the others
            logger.warning("Organization import: %s status unreadable: %s", source, format_exception_message(exc))
            statuses[source] = SourceStatus(source=source, available=False, reason="unreadable")
    return statuses


async def store_endpoint_software(db: AsyncSession, plan: ImportPlan, *, user_id: Any = None) -> int:
    """After a saved plan of an endpoint source, store each device's software and rebuild the store.

    The software of a device the source no longer returns goes with it when the
    read was complete; a device whose software read failed keeps what was stored.
    A code source's dependencies are then matched to OpenCTI vulnerabilities with
    *user_id*'s own credential, after the caller's commit (#1331, slice 4).
    Answers the documents written or removed (0: nothing to do).
    """
    from app.services.inventory import asset_store as store
    from app.services.organizations import get_primary

    if plan.source not in store.ENDPOINT_SOFTWARE_FORMATS or plan.error:
        return 0
    primary = await get_primary(db)
    if primary is None:
        return 0
    changed = await store.replace_endpoint_software(
        db, primary.id, plan.source, plan.software, complete=not plan.truncated, unread=plan.software_unread
    )
    if changed:
        await store.rebuild_from_profile(db, primary.id)
    # #5219: no finding is recorded by an inventory sync: each findings source has its own reader and schedule
    # (ctem_scanner_findings for Defender, ctem_code_findings_sync for GitHub and GitLab).
    if plan.repositories and user_id:
        # Dependencies matched to OpenCTI vulnerabilities, PURL first (#1331, slice 4).
        from app.services.ctem.cases import dependency_matches as ctem_dependency_matches

        ctem_dependency_matches.schedule_after_commit(
            db,
            organization_id=primary.id,
            user_id=str(user_id),
            software=plan.software,
            repositories=plan.repositories,
        )
    return changed


async def read_source(
    db: AsyncSession, *, user_id: uuid.UUID, section: str, source: str, filters: dict[str, Any], batch_type: str = ""
) -> ReadResult:
    """Read *section* from *source*; a failure is answered in ``error``, never raised."""
    if source not in SECTION_SOURCES.get(section, ()):
        return ReadResult(error=refused_section_message(source, section))
    try:
        return await reader_of(source).read(db, str(user_id), source, section, filters, batch_type)
    except Exception as exc:  # a platform that fails is reported, never guessed
        logger.warning("Organization import: %s unreadable: %s", source, format_exception_message(exc))
        return ReadResult(error=failure(f"{source}: {type(exc).__name__}", exc))


# ── Filter options (I/O) ──────────────────────────────────────────────


async def filter_options(db: AsyncSession, *, user_id: uuid.UUID, section: str, source: str) -> FilterOptions:
    """The values each filter of *section* offers in *source*, read live (a failure is a reason, never raised)."""
    if source not in SECTION_SOURCES.get(section, ()):
        return FilterOptions()
    try:
        return await reader_of(source).options(db, str(user_id), source, section)
    except Exception as exc:  # the dialog still opens: the filters say why they are empty
        logger.warning("Organization import: %s options unreadable: %s", source, format_exception_message(exc))
        return FilterOptions(unavailable={k: "unreadable" for k in SOURCE_FILTERS.get((section, source), ())})


async def preview_import(
    db: AsyncSession,
    *,
    user_id: uuid.UUID,
    section: str,
    source: str,
    filters: dict[str, Any],
    batch_type: str = "",
    remove_gone: bool = False,
    excluded_ids: list[str] | None = None,
    sync_id: str = "",
) -> tuple[ImportPlan, int | None]:
    """The import plan, and the profile version it starts from (writes nothing).

    Assets and asset groups are planned against the records (#1543) when the
    organization exists: :func:`apply_import` then writes them row by row. The
    other sections, and a platform with no profile yet, plan on the profile.
    """
    from app.services.organization import profile as org_context

    current = await org_context.current_version(db)
    read = await read_source(
        db, user_id=user_id, section=section, source=source, filters=filters, batch_type=batch_type
    )
    if section in RECORD_SECTIONS and current is not None:
        plan = await _plan_on_records(
            db, section, source, read, remove_gone=remove_gone, excluded_ids=excluded_ids, sync_id=sync_id
        )
        if plan is not None:
            return plan, current.version
    if section in SOFTWARE_SECTIONS:
        return await _plan_on_software(db, source, read, sync_id=sync_id), (current.version if current else None)
    base = org_context.parse_profile(org_context.profile_json(current))
    plan = plan_import(base, section, source, read, remove_gone=remove_gone, excluded_ids=excluded_ids, sync_id=sync_id)
    return plan, (current.version if current else None)


async def _plan_on_records(
    db: AsyncSession,
    section: str,
    source: str,
    read: ReadResult,
    *,
    remove_gone: bool,
    excluded_ids: list[str] | None,
    sync_id: str,
) -> ImportPlan | None:
    """The record plan of an asset or group import (``None``: no organization yet)."""
    from app.services.inventory import asset_records as records

    org = await records.ensure_records(db)
    if org is None:
        return None
    refs = [
        (source, str(getattr(r, "external_id", "") or ""))
        for r in [*read.rows, *read.update_only]
        if str(getattr(r, "external_id", "") or "")
    ]
    stored = await records.rows_by_ref(db, org, section, refs)
    _attr, name_attr, _cap, _local = SOURCED_FIELDS[section]
    names = await records.name_owners(
        db, org, section, [str(getattr(r, name_attr, "") or "") for r in read.rows], source=source
    )
    gone_known = bool(excluded_ids) or (not read.truncated and not read.error)
    source_rows = (
        [StoredRow(e, n, s) for e, n, s in await records.source_refs(db, org, section, source)] if gone_known else []
    )
    validate = records.validate_asset if section == "assets" else records.validate_group

    def checked(value: dict[str, Any]) -> dict[str, Any]:
        try:
            return validate(value)
        except records.RecordError:
            return value  # the source's own row model validated it; the write reports a bad field

    return plan_record_import(
        section,
        source,
        read,
        validate=checked,
        stored=stored,
        names=names,
        source_rows=source_rows,
        remove_gone=remove_gone,
        excluded_ids=excluded_ids,
        sync_id=sync_id,
        organization_id=org,
        marked=await records.missing_refs(db, org, source) if section == "assets" and not read.error else (),
        precedence=await records.person_precedence(db, org, stored.values()),
        removals=(
            await asset_retention.source_removals(db, org, source) if section == "assets" and not read.error else None
        ),
    )


#: Sections whose rows are Software entities (#5261): never a profile row.
SOFTWARE_SECTIONS: frozenset[str] = frozenset({"software"})


def plan_software_import(
    source: str, read: ReadResult, *, existing: set[tuple[str, str]], organization_id: uuid.UUID, sync_id: str = ""
) -> ImportPlan:
    """What importing *read* into the organization's Software entities does (no I/O, #5261).

    A product no Software holds is planned in ``writes`` (a declared software,
    ``origin`` ``manual``, its source *source*); one already held (same vendor
    and product, or the product alone for a row with no vendor) is
    ``unchanged``: the import never takes over a software another source or
    an administrator owns. Nothing is removed: a declared software leaves by an
    administrator's delete. *existing* holds the stored ``(vendor, product)``
    keys (``software_store.software_keys``).
    """
    from app.services.inventory.rows import name_key

    plan = ImportPlan(
        section="software",
        source=source,
        source_total=read.total,
        read=len(read.rows),
        truncated=read.truncated,
        error=read.error,
        sync_id=sync_id[:64],
        organization_id=organization_id,
    )
    held = set(existing)
    products = {product for _vendor, product in existing}
    for row in [] if read.error else read.rows:
        value = row.model_dump(mode="json") if hasattr(row, "model_dump") else dict(row)
        product = str(value.get("product") or "").strip()
        if not product:
            continue
        vendor = str(value.get("vendor") or "").strip()
        key = (name_key(vendor), name_key(product))
        if key in held or (not vendor and key[1] in products):
            plan.unchanged.append(product)
            continue
        held.add(key)
        products.add(key[1])
        plan.new.append(product)
        plan.writes.append(
            {
                "vendor": vendor,
                "product": product,
                "cpe": str(value.get("cpe") or ""),
                "version": str(value.get("version") or ""),
            }
        )
    plan.sample = [
        row.model_dump(mode="json") if hasattr(row, "model_dump") else row for row in read.rows[:SAMPLE_SIZE]
    ]
    return plan


async def _plan_on_software(db: AsyncSession, source: str, read: ReadResult, *, sync_id: str) -> ImportPlan:
    """The software plan of an import (#5261); refused until the organization exists."""
    from app.services.inventory import asset_records as records
    from app.services.inventory import software_store

    org = await records.ensure_records(db)
    if org is None:
        return ImportPlan(
            section="software",
            source=source,
            source_total=read.total,
            read=len(read.rows),
            error="save the organization profile first, then import its software",
        )
    existing = await software_store.software_keys(db, org)
    return plan_software_import(source, read, existing=existing, organization_id=org, sync_id=sync_id)


async def _apply_software_import(db: AsyncSession, plan: ImportPlan) -> int:
    """Create the declared software of a software plan (#5261); a key taken since the preview is skipped."""
    from app.services.inventory import software_store

    assert plan.organization_id is not None  # noqa: S101 - checked by the caller
    created = 0
    for write in plan.writes:
        try:
            async with db.begin_nested():
                await software_store.create_software(
                    db,
                    plan.organization_id,
                    vendor=write["vendor"],
                    product=write["product"],
                    cpe=write["cpe"],
                    version=write["version"],
                    source=plan.source,
                )
            created += 1
        except software_store.SoftwareError as exc:
            logger.info("Software import of %s: %s skipped: %s", plan.source, write["product"], exc)
    return created


#: Rows one record write statement carries (#2629): a 10,000-row upsert timed out on a large inventory.
RECORD_WRITE_BATCH = 1000


async def apply_record_import(db: AsyncSession, plan: ImportPlan, *, actor: str) -> int:
    """Write a record plan (#1543): its rows in batches, then its removals; answers the rows written or removed.

    Origin ``sync:<id>`` for a sync (it owns its rows), else ``import``; each
    changed row is in the change log, its identity cluster re-matched. No
    profile version is saved (the caller commits).
    """
    from app.services.inventory import asset_records as records

    if plan.organization_id is None or plan.error:
        return 0
    if plan.section in SOFTWARE_SECTIONS:
        return await _apply_software_import(db, plan)
    origin = f"sync:{plan.sync_id}" if plan.sync_id else "import"
    count = 0
    # #2629: statements small enough for the database's statement timeout on a large inventory.
    step = min(records.MAX_BATCH, RECORD_WRITE_BATCH)
    for start in range(0, len(plan.writes), step):
        result = await records.write_rows(
            db,
            plan.organization_id,
            plan.section,
            plan.writes[start : start + step],
            origin=origin,
            actor=actor,
        )
        count += len(result.created) + len(result.updated)
    if plan.remove_refs:
        count += len(
            await records.remove_rows(
                db, plan.organization_id, plan.section, plan.remove_refs, origin=origin, actor=actor
            )
        )
    rows_changed = count
    if plan.section == "assets":
        # #6723: after the writes, so a record this run wrote back is judged on its new values.
        plan.newly_missing = await records.mark_missing(
            db,
            plan.organization_id,
            plan.source,
            sync_id=plan.sync_id,
            missing=plan.missing,
            returned=plan.returned,
        )
        if plan.removals_listed or plan.removals_unlisted:
            await asset_retention.note_read(
                db,
                plan.organization_id,
                plan.source,
                listed=plan.removals_listed,
                unlisted=plan.removals_unlisted,
            )
    if plan.section in RECORD_SECTIONS and plan.members and plan.members_source:
        # #1556: the source's memberships, after its group rows exist; a hand membership is never touched.
        # #4028: an assets import carries them too, written after its records exist, so a record the
        # assets sync creates joins its groups in the same run whatever the order of the two syncs.
        synced = await records.sync_group_members(
            db,
            plan.organization_id,
            plan.source,
            plan.members,
            member_source=plan.members_source,
            sync_id=plan.sync_id,
        )
        count += synced.added + synced.removed
    if plan.section == "assets" and rows_changed:
        # #3929: an asset only one source knows may be a drift; the providers that read it so declare it.
        from app.services.ctem.sources import reads

        await reads.after_asset_writes(db, plan.organization_id)
    return count


def provenance(plan: ImportPlan, filters: dict[str, Any]) -> dict[str, dict[str, str]]:
    """The ``sources`` entry the saved version keeps for the field the import wrote."""
    used = ", ".join(f"{k}={v}" for k, v in sorted(filters.items()) if v not in (None, "", [], {}))
    basis = f"import of {plan.section}: {len(plan.new)} new, {len(plan.updated)} updated"
    if plan.gone:
        removed = len(plan.gone) - len(plan.gone_kept) if plan.remove_gone else 0
        basis += f", {len(plan.gone)} no longer in the source ({removed} removed, {len(plan.gone) - removed} kept)"
    if plan.excluded:
        basis += f", {len(plan.excluded)} excluded by the sync"
    basis += f"; read {datetime.now(UTC).strftime('%Y-%m-%dT%H:%MZ')}"
    if used:
        basis += f"; filters {used}"[:400]
    return {SECTION_FIELD[plan.section]: {"source": plan.source, "basis": basis[:500]}}
