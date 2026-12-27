# SPDX-License-Identifier: Apache-2.0

"""What the inventory listed on the devices of an accepted case, so an absence can prove a removal (#6862).

The software of a device is written again at every inventory rebuild: once a product is gone nothing says it was ever
there. A product the inventory never listed reads the same as one that was removed, and an accepted risk must not end on
that. So the case sweep keeps, on the case, which source record listed which product and version on which device while
the case is accepted (:data:`KIND`, one event each time something new is read, never served in the history).

"Product not seen" then ends an acceptance (:func:`weigh`) only when every source record known to have listed the
product on the device was read again since, whole, and lists it no more. A record its source removed, stopped returning
or replaced proves nothing, nor does a read that failed (its former list is kept, so the product is still listed), an
empty list, or one that reached the cap of what a record keeps.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ctem_case import CtemCase, CtemCaseEvent

if TYPE_CHECKING:
    from app.services.ctem_case_unaffected_close import Verdict

#: The case event holding what the inventory listed: ``evidence`` the :class:`Listed` entries as JSON.
KIND = "listed_software"

Ref = tuple[str, str]


@dataclass(frozen=True)
class Listed:
    """One product and version a source record listed on a device, and when the sweep read it there."""

    asset_id: str
    source: str
    external_id: str
    product: str
    version: str
    at: datetime

    @property
    def ref(self) -> Ref:
        return self.source, self.external_id

    @property
    def key(self) -> tuple[str, str, str, str, str]:
        return self.asset_id, self.source, self.external_id, _fold(self.product), self.version.casefold()


@dataclass(frozen=True)
class SourceList:
    """The software one source record lists on its device today."""

    ref: Ref
    #: ``(product key, version)`` of each entry.
    software: frozenset[tuple[str, str]]
    #: When the source last wrote that list; ``None`` when it was not read whole.
    read_at: datetime | None


def _fold(value: Any) -> str:
    """A product as the inventory keys it (``asset_store``)."""
    return " ".join(str(value or "").split()).casefold()[:200]


def _source_list(ref: Ref, software: Sequence[Any], at: datetime | None) -> SourceList:
    """*software* under the readable names the inventory stores (pure, run in a thread)."""
    from app.services.ctem_cases import as_utc
    from app.services.inventory import asset_identity as identity
    from app.services.inventory.asset_records import MAX_INLINE_SOFTWARE

    entries = [dict(entry) for entry in software if isinstance(entry, dict)]
    merged = identity.merge_software([identity.SourceRecord(source=ref[0], external_id=ref[1], software=entries)])
    listed = frozenset((_fold(e["product"]), str(e["version"]).casefold()) for e in merged)
    whole = bool(listed) and len(software) < MAX_INLINE_SOFTWARE
    return SourceList(ref, listed, as_utc(at) if whole else None)


async def _source_lists(db: AsyncSession, case: CtemCase, asset_ids: Iterable[str]) -> dict[str, list[SourceList]]:
    """Per asset id, what each source record a sync still returns lists on it.

    The list of an endpoint source is a document on its record, written again when it changes; another source writes it
    on the record itself. What a person typed or imported by hand is no reading of the device.
    """
    from app.models.organization_asset import OrganizationAssetSbom as Doc
    from app.models.organization_asset_record import OrganizationAssetRecord as Record
    from app.services.inventory.asset_store import ENDPOINT_SOFTWARE_FORMATS, replaced_clause

    ids = [uuid.UUID(a) for a in dict.fromkeys(asset_ids)]
    if not ids:
        return {}
    found = await db.execute(
        select(
            Record.asset_id,
            Record.source,
            Record.external_id,
            Record.sync_id,
            Record.fields["software"].label("software"),
            Record.last_seen_at,
        ).where(
            Record.organization_id == case.organization_id,
            Record.asset_id.in_(ids),
            Record.missing_since.is_(None),
            ~replaced_clause(Record.asset_id, Record.source, Record.external_id),
        )
    )
    records = found.all()
    refs = [(r.source, r.external_id) for r in records if r.source in ENDPOINT_SOFTWARE_FORMATS]
    documents: dict[Ref, Any] = {}
    if refs:
        docs = await db.execute(
            select(Doc.anchor_source, Doc.anchor_external_id, Doc.components, Doc.imported_at).where(
                Doc.organization_id == case.organization_id,
                tuple_(Doc.anchor_source, Doc.anchor_external_id).in_(refs),
                Doc.document_key == Doc.anchor_source,
                Doc.format == Doc.anchor_source,
            )
        )
        documents = {(d.anchor_source, d.anchor_external_id): d for d in docs.all()}

    def build() -> dict[str, list[SourceList]]:
        out: dict[str, list[SourceList]] = {}
        for record in records:
            ref = (record.source, record.external_id)
            inline = list(record.software or ()) if record.sync_id else []
            doc = documents.get(ref)
            if doc is None and not inline:
                continue
            software = [*inline, *((doc.components or ()) if doc is not None else ())]
            at = doc.imported_at if doc is not None else record.last_seen_at
            out.setdefault(str(record.asset_id), []).append(_source_list(ref, software, at))
        return out

    return await asyncio.to_thread(build)


async def _case_products(
    db: AsyncSession, case: CtemCase, asset_ids: Sequence[str]
) -> dict[str, dict[Ref, tuple[str, set[str]]]]:
    """Per asset id, the ``(product key, version)`` of each product of *case* listed, with its name and its sources.

    The products are those the case's own read looks for: its fix map, and what the scope gate verified. An operating
    system is no installed product.
    """
    from app.services import ctem_case_gate_products as gate_products
    from app.services import ctem_case_plan_reads as plan_reads
    from app.services import ctem_case_versions as versions

    _names, named, _ids = await versions.patch_case_members(db, case)
    plan = versions.patch_read_plan(versions.patch_products(case), [*named, case.product_label])
    gate = await gate_products.of_case(db, case)
    labels = [
        label
        for label in dict.fromkeys([*(label for label, _fix in plan), *gate.labels])
        if versions.product_keys(label) and not versions.os_family_of(label)
    ]
    if not labels or not asset_ids:
        return {}
    _covered, stored = await plan_reads._covered(db, case.organization_id, labels)
    rows = await versions._read_asset_rows(
        db, case.organization_id, (), [], None, case.id, stored=stored, asset_ids=asset_ids
    )
    out: dict[str, dict[Ref, tuple[str, set[str]]]] = {}
    for row in rows:
        if any(versions.row_matches(label, row) for label in labels):
            key = (_fold(row["product"]), str(row["version"]).casefold())
            _name, sources = out.setdefault(str(row["asset_id"]), {}).setdefault(key, (str(row["product"]), set()))
            sources.update(row["sources"] or ())
    return out


async def recorded(db: AsyncSession, case_id: uuid.UUID) -> list[Listed]:
    """What the sweeps read on the devices of the case while it was accepted, oldest first."""
    query = (
        select(CtemCaseEvent.evidence)
        .where(CtemCaseEvent.case_id == case_id, CtemCaseEvent.kind == KIND)
        .order_by(CtemCaseEvent.at.asc())
    )
    return [
        Listed(**{**entry, "at": datetime.fromisoformat(entry["at"])})
        for text in (await db.execute(query)).scalars()
        for entry in json.loads(text or "[]")
    ]


async def _record(
    db: AsyncSession, case: CtemCase, asset_ids: Sequence[str], known: Sequence[Listed], *, now: datetime
) -> None:
    """Write on *case* the products its devices list that no earlier sweep read there from the same source."""
    from app.services import ctem_case_loop as loop
    from app.services import ctem_cases as rules

    present = await _case_products(db, case, asset_ids)
    have = {entry.key for entry in known}
    seen = {(entry.asset_id, entry.source, _fold(entry.product), entry.version.casefold()) for entry in known}
    # A record is read again only for a device on which a source lists something new.
    fresh = [
        asset_id
        for asset_id, products in present.items()
        if any((asset_id, source, *key) not in seen for key, (_name, sources) in products.items() for source in sources)
    ]
    new: dict[tuple[str, ...], Listed] = {}
    for asset_id, lists in (await _source_lists(db, case, fresh)).items():
        for one in lists:
            for key in one.software & present[asset_id].keys():
                entry = Listed(asset_id, *one.ref, present[asset_id][key][0], key[1], now)
                if entry.key not in have:
                    new.setdefault(entry.key, entry)
    if new:
        rows = [{**vars(entry), "at": now.isoformat()} for _key, entry in sorted(new.items())]
        db.add(loop._event(case.id, rules.SYSTEM_ACTOR, KIND, now, evidence=json.dumps(rows)))


def removal(asset_id: str, known: Iterable[Listed], lists: Sequence[SourceList], *, since: datetime) -> str:
    """What proves that the products listed on a device were removed after *since*, empty when nothing does (pure).

    Each record known to have listed one must say so: a record that is gone may have listed another copy.
    """
    today = {one.ref: one for one in lists}
    newest: dict[Ref, dict[str, Listed]] = {}
    for entry in known:
        if entry.asset_id == asset_id or entry.ref in today:
            newest.setdefault(entry.ref, {})[_fold(entry.product)] = entry
    said: list[str] = []
    for ref, products in newest.items():
        one = today.get(ref)
        last = max(since, *(entry.at for entry in products.values()))
        if one is None or one.read_at is None or one.read_at <= last:
            return ""
        if any(product in products for product, _version in one.software):
            return ""
        said += [
            f"{entry.product} {entry.version} listed by {entry.source} on {entry.at:%Y-%m-%d}, "
            f"gone from its read of {one.read_at:%Y-%m-%d}"
            for entry in products.values()
        ]
    return "; ".join(said)


async def weigh(db: AsyncSession, case: CtemCase, verdicts: list[Verdict], *, now: datetime) -> list[Verdict]:
    """The *verdicts* of an accepted *case*, each "product not seen" with what proves the removal, if anything does.

    What the devices list now is recorded first. Raises when the inventory cannot be read: nothing ends on doubt.
    """
    from app.services.ctem_cases import as_utc

    known = await recorded(db, case.id)
    await _record(db, case, sorted({v.asset_id for v in verdicts if v.asset_id}), known, now=now)
    since = as_utc(case.state_since)
    unseen = [v.asset_id for v in verdicts if v.not_seen and v.asset_id]
    if not known or not unseen or since is None:
        return verdicts
    lists = await _source_lists(db, case, unseen)
    out: list[Verdict] = []
    for v in verdicts:
        proof = removal(v.asset_id, known, lists.get(v.asset_id, ()), since=since) if v.not_seen else ""
        out.append(replace(v, removed=proof, line=f"{v.line}; {proof}") if proof else v)
    return out


__all__ = ["KIND", "Listed", "SourceList", "recorded", "removal", "weigh"]
