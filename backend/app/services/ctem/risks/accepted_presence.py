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

The version a signal reports holds the acceptance until it is proven removed the same way, since that signal too.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ctem_case import CtemCase, CtemCaseEvent

if TYPE_CHECKING:
    from app.services.ctem.risks.close_reasons import Verdict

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
    vendor: str = ""
    package: bool = False

    @property
    def ref(self) -> Ref:
        return self.source, self.external_id

    @property
    def key(self) -> tuple[str, str, str, str, str]:
        return self.asset_id, self.source, self.external_id, _fold(self.product), self.version.casefold()


@dataclass
class Present:
    """One product and version of the case a device lists today, and its sources."""

    product: str
    vendor: str
    package: bool
    #: The product of the case it is.
    label: str
    sources: set[str]


@dataclass(frozen=True)
class Reported:
    """What the case's own signals say of one device: products, running versions, and when they last said a version."""

    products: tuple[str, ...]
    versions: tuple[str, ...]
    at: datetime | None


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
    from app.services.ctem.core.clock import as_utc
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


async def _labels(db: AsyncSession, case: CtemCase) -> list[str]:
    """The products the case's own read looks for: its fix map, and what the scope gate verified.

    With no fix known, those its signals name. An operating system is no installed product.
    """
    from app.services.ctem.assets import case_gate_products as gate_products
    from app.services.ctem.assets import case_versions as versions
    from app.services.ctem.assets import product_keys

    _names, named, _ids = await versions.patch_case_members(db, case)
    products = versions.patch_products(case)
    plan = [label for label, _fix in versions.patch_read_plan(products, [*named, case.product_label])]
    gate = await gate_products.of_case(db, case)
    return [
        label
        for label in dict.fromkeys([*(plan if products else named), *gate.labels])
        if product_keys.product_keys(label) and not product_keys.os_family_of(label)
    ]


async def _case_products(
    db: AsyncSession, case: CtemCase, labels: Sequence[str], asset_ids: Sequence[str]
) -> dict[str, dict[Ref, Present]]:
    """Per asset id, the ``(product key, version)`` of each of the *labels* listed on it."""
    from app.services.ctem.assets import inventory_rows, running_reads

    if not labels or not asset_ids:
        return {}
    _covered, stored = await running_reads.covered_products(db, case.organization_id, labels)
    rows = await inventory_rows.read_asset_rows(
        db, case.organization_id, (), [], None, case.id, stored=stored, asset_ids=asset_ids
    )
    out: dict[str, dict[Ref, Present]] = {}
    for row in rows:
        label = next((label for label in labels if inventory_rows.row_matches(label, row)), None)
        if label is None:
            continue
        new = Present(str(row["product"]), str(row.get("vendor") or ""), bool(row.get("package")), label, set())
        key = (_fold(row["product"]), str(row["version"]).casefold())
        out.setdefault(str(row["asset_id"]), {}).setdefault(key, new).sources.update(row["sources"] or ())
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
    db: AsyncSession,
    case: CtemCase,
    present: Mapping[str, dict[Ref, Present]],
    known: Sequence[Listed],
    *,
    now: datetime,
) -> None:
    """Write on *case* the products its devices list that no earlier sweep read there from the same source."""
    from app.services.ctem.core.system_actor import SYSTEM_ACTOR
    from app.services.ctem.risks import case_events

    have = {entry.key for entry in known}
    seen = {(entry.asset_id, entry.source, _fold(entry.product), entry.version.casefold()) for entry in known}
    # A record is read again only for a device on which a source lists something new.
    fresh = [
        asset_id
        for asset_id, products in present.items()
        if any((asset_id, source, *key) not in seen for key, one in products.items() for source in one.sources)
    ]
    new: dict[tuple[str, ...], Listed] = {}
    for asset_id, lists in (await _source_lists(db, case, fresh)).items():
        for one in lists:
            for key in one.software & present[asset_id].keys():
                found = present[asset_id][key]
                entry = Listed(asset_id, *one.ref, found.product, key[1], now, found.vendor, found.package)
                if entry.key not in have:
                    new.setdefault(entry.key, entry)
    if new:
        rows = [{**vars(entry), "at": now.isoformat()} for _key, entry in sorted(new.items())]
        db.add(case_events.case_event(case.id, SYSTEM_ACTOR, KIND, now, evidence=json.dumps(rows)))


def removal(
    asset_id: str,
    known: Iterable[Listed],
    lists: Sequence[SourceList],
    *,
    since: datetime,
    unaffected: frozenset[Ref] = frozenset(),
) -> str:
    """What proves that the products listed on a device were removed after *since*, empty when nothing does (pure).

    Each record known to have listed one must say so: a record that is gone may have listed another copy.
    *unaffected* are the ``(product key, version)`` the flaw does not touch: they may stay.
    """
    today = {one.ref: one for one in lists}
    listed: dict[Ref, dict[Ref, Listed]] = {}
    for entry in known:
        what = (_fold(entry.product), entry.version.casefold())
        if (entry.asset_id == asset_id or entry.ref in today) and what not in unaffected:
            listed.setdefault(entry.ref, {})[what] = entry
    said: list[str] = []
    for ref, entries in listed.items():
        one = today.get(ref)
        last = max(since, *(entry.at for entry in entries.values()))
        if one is None or one.read_at is None or one.read_at <= last:
            return ""
        products = {product for product, _version in entries}
        if any(product in products and (product, version) not in unaffected for product, version in one.software):
            return ""
        said += [
            f"{entry.product} {entry.version} listed by {entry.source} on {entry.at:%Y-%m-%d}, "
            f"gone from its read of {one.read_at:%Y-%m-%d}"
            for entry in entries.values()
        ]
    return "; ".join(said)


def covers(known: Sequence[Listed], reported: Reported, products: Sequence[str], fixes: Sequence[str]) -> bool:
    """Whether what the inventory listed on a device is what its signals report there (pure).

    *known* are the entries of the device, *products* those the case reads, *fixes* those its fixes name. Each product
    of the case the signals name was listed, each product with a fix when they name none; so was each version they
    report. The removal of one product says nothing of another.
    """
    from app.services.ctem.assets.fixed_version import compare_versions
    from app.services.ctem.assets.inventory_rows import matches_case

    def read(product: str) -> bool:
        return any(matches_case(label, None, product) or matches_case(product, None, label) for label in products)

    def listed(product: str) -> bool:
        return any(matches_case(product, e.vendor, e.product, package=e.package) for e in known)

    def ran(version: str) -> bool:
        return any(
            e.version.casefold() == version.casefold() or compare_versions(e.version, version) == 0 for e in known
        )

    needed = [product for product in reported.products if read(product)] or list(fixes)
    return bool(needed) and all(map(listed, needed)) and all(map(ran, reported.versions))


async def _reported(db: AsyncSession, case: CtemCase, signals: Sequence[Any], verdict: Verdict) -> Reported:
    """What the *signals* that name the device of *verdict* say of it."""
    from app.services.ctem.assets.asset_keys import asset_key
    from app.services.ctem.assets.signal_facts import signal_products, signal_running_version
    from app.services.ctem.core.clock import as_utc
    from app.services.ctem.risks.close_reasons import names_of

    named = await names_of(db, case, list(signals))
    keys = {asset_key(name) for name in (verdict.name, *verdict.aliases)}
    products: dict[str, None] = {}
    versions: dict[str, None] = {}
    dates: list[datetime] = []
    for signal in signals:
        names = named.of(signal)
        if not any(asset_key(n) in keys or str(named.asset_ids.get(n) or "") == verdict.asset_id for n in names):
            continue
        products.update(dict.fromkeys(signal_products(signal)))
        if version := signal_running_version(signal.evidence):
            versions.update(dict.fromkeys(version.split(", ")))
            dates += [at for at in (as_utc(signal.observed_at), as_utc(signal.last_seen_at)) if at is not None]
    return Reported(tuple(products), tuple(versions), max(dates, default=None))


async def _unaffected(db: AsyncSession, case: CtemCase, present: Mapping[Ref, Present]) -> frozenset[Ref]:
    """The products listed on a device that the ranges stated for the flaw leave out, on a case with no fix.

    A case with a fix compares each version it reads with it already.
    """
    from app.services.ctem.assets import case_versions as versions
    from app.services.ctem.assets import inventory_rows

    if not present or versions.patch_products(case):
        return frozenset()
    flaw = await versions.flaw_of_case(db, case)
    if not flaw.ranges:
        return frozenset()
    return frozenset(
        key
        for key, one in present.items()
        if versions.status_on_own_line(one.label, key[1], (), flaw)[0] in ("fixed", inventory_rows.NOT_AFFECTED)
    )


async def weigh(
    db: AsyncSession, case: CtemCase, verdicts: list[Verdict], signals: Sequence[Any], *, now: datetime
) -> list[Verdict]:
    """The *verdicts* of an accepted *case*, with what proves a removal where the inventory reads no product of it.

    A device exposed only by the version its own signal reports is not affected once that version is proven removed
    since the signal. What the devices list now is recorded first. Raises when the inventory cannot be read: nothing
    ends on doubt.
    """
    from app.services.ctem.assets.case_versions import patch_products
    from app.services.ctem.core.clock import as_utc
    from app.services.ctem.risks.close_reasons import NOT_AFFECTED

    known = await recorded(db, case.id)
    labels = await _labels(db, case)
    present = await _case_products(db, case, labels, sorted({v.asset_id for v in verdicts if v.asset_id}))
    await _record(db, case, present, known, now=now)
    since = as_utc(case.state_since)
    asked = [v for v in verdicts if v.asset_id and (v.not_seen or v.by_signal)]
    if not known or not asked or since is None:
        return verdicts
    lists = await _source_lists(db, case, [v.asset_id for v in asked])
    fixes = [product for product, _fix in patch_products(case)]
    out: list[Verdict] = []
    for v in verdicts:
        if v not in asked:
            out.append(v)
            continue
        listed = present.get(v.asset_id, {})
        unaffected = await _unaffected(db, case, listed)
        said = await _reported(db, case, signals, v)
        bound = max(since, said.at) if v.by_signal and said.at else since
        sources = lists.get(v.asset_id, [])
        refs = {one.ref for one in sources}
        proof = ""
        if (
            unaffected >= listed.keys()
            and not (v.by_signal and (not said.versions or said.at is None))
            and covers([e for e in known if e.asset_id == v.asset_id or e.ref in refs], said, labels, fixes)
        ):
            proof = removal(v.asset_id, known, sources, since=bound, unaffected=unaffected)
        if not proof:
            out.append(v)
        elif v.by_signal:
            line = f"{v.name}: not affected, version {', '.join(said.versions)} of its signal is gone; {proof}"
            out.append(replace(v, verdict=NOT_AFFECTED, line=line, removed=proof, reported_at=said.at))
        else:
            out.append(replace(v, removed=proof, line=f"{v.line}; {proof}"))
    return out


__all__ = ["KIND", "Listed", "Reported", "SourceList", "covers", "recorded", "removal", "weigh"]
