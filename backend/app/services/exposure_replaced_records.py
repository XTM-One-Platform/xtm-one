# SPDX-License-Identifier: Apache-2.0

"""What the finding of a replaced EDR record says today: the one rule (#6688).

An EDR gives a computer enrolled again a new record and keeps the old one for weeks, with its findings. The inventory
joins both in one asset and marks the old record replaced (#6627). The old record is silent for ever, so its own
activity says nothing of the computer: a finding on it is judged on the CURRENT record of the same asset
(:func:`judge`, pure). It is settled when that record does not hold the same finding, and

- the EDR assessed that record: it has listed at least one finding on it, whatever the CVE; or
- the computer runs a version at or above the fix of its own release line (the comparison of the case's table,
  ``inventory_rows.patch_product_states``), read since the old record's last contact; a line no fix names proves
  nothing.

Otherwise it is not settled: the new record is not assessed yet, or lists the finding itself.

Three readers ask this rule, so they never disagree: a read (:func:`settled_of_read`: a settled finding is stored
fixed, still listed or not, so the figures, the destinations and the case members follow the stored state with no
filter of their own), the case's asset table and the pass that closes a case (:func:`current_findings`), for the time
between two reads.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import Any, NamedTuple

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.exposure_finding_holds import DeviceActivity, proven_gone

#: Values one statement binds at most.
BATCH = 1000
#: Why a finding of a replaced record is settled.
BY_VERSION = "version"
BY_ASSESSMENT = "assessment"

#: ``(product, its fix or its fix per release line)`` pairs, ``ctem_case_versions.patch_products``.
Products = Sequence[tuple[str, "str | list[str]"]]
#: How a source's finding becomes a signal's fields, ``ctem_code_findings.FindingSpec.fields``.
FieldsOf = Callable[[Mapping[str, Any]], "dict[str, Any] | None"]


class Ref(NamedTuple):
    """One finding of one record: its provider, the record's id at the source and the finding's key."""

    provider: str
    asset_key: str
    finding_key: str


@dataclass(frozen=True)
class OldFinding:
    """A finding on a record that may be replaced, stored or only read."""

    ref: Ref
    external_id: str = ""
    software_vendor: str = ""
    software_product: str = ""


@dataclass(frozen=True)
class Reading:
    """What the inventory reads of the finding's product on the computer today."""

    versions: tuple[str, ...] = ()
    read_at: datetime | None = None
    #: Whether every version read is at or above the fix of its own release line.
    on_fix: bool = False
    #: Whether one of them is below it: the computer is exposed, whatever its record says.
    below_fix: bool = False


@dataclass(frozen=True)
class CurrentRecord:
    """What the EDR says of one current record: when it last listed anything on it, and the finding asked for."""

    external_id: str
    assessed: bool = False
    assessed_at: datetime | None = None
    holds: bool = False


@dataclass(frozen=True)
class Judgement:
    """What the current record makes of a replaced record's finding."""

    settled: bool
    why: str = ""
    #: The date of the evidence: the version's reading, or the last listing on the current record.
    at: datetime | None = None
    reading: Reading = field(default_factory=Reading)
    asset_id: uuid.UUID | None = None
    #: The current record that holds the same finding, when one does.
    held_by: str = ""


def _aware(value: datetime | None) -> datetime | None:
    return value if value is None or value.tzinfo else value.replace(tzinfo=UTC)


def _newest(values: Iterable[datetime | None]) -> datetime | None:
    return max((at for v in values if (at := _aware(v)) is not None), default=None)


def judge(
    current: Sequence[CurrentRecord], reading: Reading | None = None, asset_id: uuid.UUID | None = None
) -> Judgement:
    """THE one rule, see the module (pure): every current record counts, and none at all settles nothing."""
    reading = reading or Reading()
    holder = next((c.external_id for c in current if c.holds), "")
    if not current or holder:
        return Judgement(False, reading=reading, asset_id=asset_id, held_by=holder)
    if all(c.assessed for c in current):
        at = _newest(c.assessed_at for c in current)
        return Judgement(True, BY_ASSESSMENT, at, reading, asset_id)
    if reading.on_fix:
        return Judgement(True, BY_VERSION, reading.read_at, reading, asset_id)
    return Judgement(False, reading=reading, asset_id=asset_id)


def _family(finding: OldFinding) -> str | None:
    """The OS family the finding is about, ``None`` for any other product or when it names none (pure)."""
    from app.services.ctem.assets.product_keys import os_family_of

    vendor, product = finding.software_vendor, finding.software_product
    return os_family_of(product) or os_family_of(f"{vendor} {product}".strip())


def read_version(
    finding: OldFinding,
    products: Products,
    *,
    os_row: Mapping[str, Any] | None,
    software: Sequence[Mapping[str, Any]],
    flaw: Any = None,
) -> Reading:
    """What the asset runs of the finding's product, against the case's fixes (pure).

    *os_row* is ``{os_family, os_version, last_seen}`` of the asset, *software* its rows (vendor, product, version,
    last_seen). Only the products the finding is about are compared, all of them when it names none. #6750: *flaw* is
    what the sources state on the case (``case_flaw.CaseFlaw``).
    """
    from app.services.ctem.assets import case_flaw, inventory_rows, product_keys
    from app.services.ctem.assets import case_versions as versions
    from app.services.ctem.assets.case_products import is_case_product

    flaw = flaw or case_flaw.NO_FLAW
    named = {"software_vendor": finding.software_vendor, "software_product": finding.software_product}
    family = _family(finding)
    asset_family = str((os_row or {}).get("os_family") or "")
    os_version = str((os_row or {}).get("os_version") or "").strip()
    about = [
        (p, f)
        for p, f in products
        if not finding.software_product
        or (family is not None and product_keys.os_family_of(p) == family)
        or (family is None and is_case_product(named, [p]))
    ]
    states: list[str] = []
    shown: list[str] = []
    dates: list[datetime | None] = []
    os_products = versions.os_product_fixes(about).get(asset_family, [])
    if os_version and os_products:
        asset = {"asset_id": "asset", "name": "asset", "os_version": os_version, "source": "inventory"}
        placed, unplaced = versions.os_assets_by_product([asset], os_products)
        states += ["not_comparable"] * len(unplaced)
        for product, fixed in ((p, f) for p, f in about if placed.get(p)):
            rows = versions.os_rows(placed[product], product_label=product)
            found = inventory_rows.patch_product_states(product, fixed, rows, flaw)
            states += [str(s["seen"].get("status") or "") for s in found.values()]
    if os_version and (os_products or (family is not None and family == asset_family)):
        shown.append(os_version)
        dates.append((os_row or {}).get("last_seen"))
    if family is None:
        label = " ".join(part for part in (finding.software_vendor, finding.software_product) if part)
        rows = [{**r, "asset_id": "asset", "name": "asset"} for r in software]
        for product, fixed in ((p, f) for p, f in about if product_keys.os_family_of(p) is None):
            found = inventory_rows.patch_product_states(product, fixed, rows, flaw)
            states += [str(s["seen"].get("status") or "") for s in found.values()]
        wanted = [label] if finding.software_product else [p for p, _f in about if product_keys.os_family_of(p) is None]
        mine = [r for r in rows if any(inventory_rows.row_matches(w, r) for w in wanted)]
        for row in case_flaw.newest_readings(mine):
            if (version := str(row.get("version") or "")) and version != inventory_rows.UNKNOWN:
                shown.append(version)
                dates.append(row.get("last_seen"))
    on_fix = bool(states) and all(s == "fixed" for s in states)
    # The oldest of the readings: what every one of them proves.
    known = [d for d in (_aware(d) for d in dates) if d is not None]
    read_at = min(known) if len(known) == len(dates) and known else None
    return Reading(tuple(dict.fromkeys(shown)), read_at, on_fix, "below_fixed" in states)


@dataclass
class _Records:
    """The replaced records of a set of findings, and the records their computers report under today."""

    #: ``(provider, replaced external id)`` -> its asset.
    replaced: dict[tuple[str, str], uuid.UUID] = field(default_factory=dict)
    #: ``(provider, replaced external id)`` -> its last contact.
    last_contact: dict[tuple[str, str], datetime | None] = field(default_factory=dict)
    #: ``(provider, asset)`` -> the external ids of its current records.
    current: dict[tuple[str, uuid.UUID], list[str]] = field(default_factory=dict)


def _batches(values: Iterable[Any]) -> Iterable[list[Any]]:
    listed = list(dict.fromkeys(values))
    return (listed[start : start + BATCH] for start in range(0, len(listed), BATCH))


async def _records(db: AsyncSession, organization_id: uuid.UUID, keys: Iterable[tuple[str, str]]) -> _Records:
    """Which of the ``(provider, external id)`` *keys* are replaced EDR records, with their current ones."""
    from app.models.organization_asset import OrganizationAssetSource as Src
    from app.services.inventory.asset_identity import is_edr
    from app.services.inventory.asset_store import REPLACED

    out = _Records()
    by_provider: dict[str, list[str]] = {}
    for provider, external_id in keys:
        if is_edr(provider) and external_id:
            by_provider.setdefault(provider, []).append(external_id)
    for provider, ids in by_provider.items():
        for batch in _batches(ids):
            found = await db.execute(
                select(Src.external_id, Src.asset_id, Src.last_seen_at).where(
                    Src.organization_id == organization_id,
                    Src.source == provider,
                    Src.external_id.in_(batch),
                    Src.fields.has_key(REPLACED),
                )
            )
            for external_id, asset_id, at in found.all():
                out.replaced[provider, str(external_id)] = asset_id
                out.last_contact[provider, str(external_id)] = _aware(at)
        for assets in _batches(a for (p, _e), a in out.replaced.items() if p == provider):
            found = await db.execute(
                select(Src.asset_id, Src.external_id).where(
                    Src.organization_id == organization_id,
                    Src.source == provider,
                    Src.asset_id.in_(assets),
                    ~Src.fields.has_key(REPLACED),
                )
            )
            for asset_id, external_id in found.all():
                out.current.setdefault((provider, asset_id), []).append(str(external_id))
    return out


async def _stored(
    db: AsyncSession, organization_id: uuid.UUID, provider: str, records: Iterable[str], keys: Collection[str]
) -> tuple[dict[str, datetime | None], dict[tuple[str, str], datetime | None]]:
    """What the layer holds of the current *records*: per record its last listing; the open findings among *keys*."""
    from app.models.exposure_finding import ExposureFinding as F
    from app.services.exposure_findings import provider_keys

    assessed: dict[str, datetime | None] = {}
    still_open: dict[tuple[str, str], datetime | None] = {}
    for batch in _batches(records):
        scope = (
            F.organization_id == organization_id,
            F.source_provider.in_(provider_keys([provider])),
            F.asset_key.in_(batch),
        )
        listed = await db.execute(select(F.asset_key, func.max(F.last_seen_at)).where(*scope).group_by(F.asset_key))
        assessed.update({str(k): at for k, at in listed.all()})
        wanted = [F.finding_key.in_(sorted(keys))] if len(keys) <= BATCH else []
        found = await db.execute(
            select(F.asset_key, F.finding_key, F.last_seen_at).where(*scope, *wanted, F.state == "open")
        )
        still_open.update({(str(a), str(k)): at for a, k, at in found.all() if k in keys})
    return assessed, still_open


async def _inventory(
    db: AsyncSession, organization_id: uuid.UUID, assets: Collection[uuid.UUID], records: _Records, *, software: bool
) -> tuple[dict[uuid.UUID, dict[str, Any]], dict[uuid.UUID, list[dict[str, Any]]]]:
    """The OS and the software the inventory reads on *assets*, never what only a replaced record says."""
    from app.models.organization_asset import OrganizationAsset as A
    from app.models.organization_asset import OrganizationAssetSoftware as Soft
    from app.models.organization_asset import OrganizationAssetSource as Src
    from app.services.ctem.assets.inventory_rows import carried_by_package

    systems: dict[uuid.UUID, dict[str, Any]] = {}
    installed: dict[uuid.UUID, list[dict[str, Any]]] = {}
    for batch in _batches(assets):
        seen = {
            (asset_id, str(source), str(external_id)): at
            for asset_id, source, external_id, at in (
                await db.execute(
                    select(Src.asset_id, Src.source, Src.external_id, Src.last_seen_at).where(Src.asset_id.in_(batch))
                )
            ).all()
        }
        found = await db.execute(
            select(A.id, A.fields["os_family"], A.fields["os_version"]).where(
                A.organization_id == organization_id, A.id.in_(batch)
            )
        )
        for asset_id, family, version in found.all():
            version = version if isinstance(version, Mapping) else {}
            family = family if isinstance(family, Mapping) else {}
            source, external_id = str(version.get("source") or ""), str(version.get("external_id") or "")
            stale = (source, external_id) in records.replaced
            systems[asset_id] = {
                "os_family": family.get("value"),
                "os_version": None if stale else version.get("value"),
                "last_seen": seen.get((asset_id, source, external_id)),
            }
        if not software:
            continue
        rows = await db.execute(
            select(
                Soft.asset_id,
                Soft.vendor,
                Soft.product,
                Soft.version,
                Soft.raw_product,
                Soft.last_seen_at,
                carried_by_package(Soft),
            ).where(Soft.organization_id == organization_id, Soft.asset_id.in_(batch))
        )
        for asset_id, vendor, product, version, raw_product, at, package in rows.all():
            installed.setdefault(asset_id, []).append(
                {
                    **{"vendor": vendor, "product": product, "version": version},
                    **{"raw_product": raw_product, "last_seen": at, "package": package},
                }
            )
    return systems, installed


async def _judge_all(
    db: AsyncSession,
    organization_id: uuid.UUID,
    findings: Sequence[OldFinding],
    records: _Records,
    *,
    products_of: Callable[[OldFinding], Iterable[Products]],
    flaw_of: Callable[[OldFinding], Any],
    listed: Mapping[str, Collection[str]] | None = None,
    activity: Mapping[str, DeviceActivity] | None = None,
    show_versions: bool = False,
) -> dict[OldFinding, Judgement]:
    """:func:`judge` for each of the *findings* that sit on a replaced record.

    *listed* (a read): per record read whole, the finding keys it lists now; it wins over what is stored, and a stored
    finding it no longer lists counts as held until *activity* proves it gone, as ``exposure_finding_holds`` says.
    *show_versions*: the caller shows what the computer runs.
    """
    old = [f for f in findings if (f.ref.provider, f.ref.asset_key) in records.replaced]
    if not old:
        return {}
    listed = listed or {}
    stored: dict[str, tuple[dict[str, datetime | None], dict[tuple[str, str], datetime | None]]] = {}
    for provider in {f.ref.provider for f in old}:
        refs = [e for (p, _a), ids in records.current.items() if p == provider for e in ids]
        keys = {f.ref.finding_key for f in old if f.ref.provider == provider}
        stored[provider] = await _stored(db, organization_id, provider, refs, keys)

    def _holds(provider: str, record: str, key: str) -> bool:
        still_open = stored[provider][1]
        if record not in listed:
            return (record, key) in still_open
        if key in listed[record]:
            return True
        if (record, key) not in still_open:
            return False
        if activity is None:
            return False
        return not listed[record] or not proven_gone(_aware(still_open[record, key]), activity.get(record))

    def _current(finding: OldFinding) -> list[CurrentRecord]:
        provider, asset_key, key = finding.ref
        asset_id = records.replaced[provider, asset_key]
        assessed = stored[provider][0]
        return [
            CurrentRecord(r, bool(listed.get(r)) or r in assessed, assessed.get(r), _holds(provider, r, key))
            for r in records.current.get((provider, asset_id), ())
        ]

    products = {f: [p for group in products_of(f) for p in group] for f in old}
    out = {f: judge(_current(f), asset_id=records.replaced[f.ref.provider, f.ref.asset_key]) for f in old}
    # The version is read where it can settle the finding, and on every one for a reader that shows it.
    wanted = [f for f in old if show_versions or (products[f] and not out[f].settled and not out[f].held_by)]
    if not wanted:
        return out
    assets = {records.replaced[f.ref.provider, f.ref.asset_key] for f in wanted}
    software = any(_family(f) is None for f in wanted)
    systems, installed = await _inventory(db, organization_id, assets, records, software=software)
    for finding in wanted:
        record = (finding.ref.provider, finding.ref.asset_key)
        asset_id = records.replaced[record]
        reading = read_version(
            finding,
            products[finding],
            os_row=systems.get(asset_id),
            software=installed.get(asset_id, ()),
            flaw=flaw_of(finding),
        )
        since = records.last_contact.get(record)
        if reading.read_at is None or (since is not None and reading.read_at < since):
            # Read before the old record's last contact: it says nothing of the computer as enrolled today.
            reading = replace(reading, on_fix=False, below_fix=False)
        out[finding] = judge(_current(finding), reading, asset_id)
    return out


@dataclass
class SettledRead:
    """The findings of replaced records one read settles, listed again or not."""

    #: Per replaced record, the finding keys settled.
    keys: dict[str, set[str]] = field(default_factory=dict)
    #: The signal keys of the same findings.
    external_ids: set[str] = field(default_factory=set)
    #: Of :attr:`keys`, the ones the EDR's assessment settled, whatever the product.
    assessed: dict[str, set[str]] = field(default_factory=dict)

    def covers(self, signal_key: str) -> bool:
        """Whether *signal_key* (``<device>:<cve>:...``) is settled, one with no finding of its own included (pure).

        One row stands for a CVE two products of a device share, so the other product's signal has none: the EDR's
        assessment settles both, a version read of one product never settles the other.
        """
        device, *rest = signal_key.split(":")
        return signal_key in self.external_ids or any(part.upper() in self.assessed.get(device, ()) for part in rest)

    def without(
        self, findings: Mapping[str, list[dict[str, Any]]], fields_of: FieldsOf
    ) -> dict[str, list[dict[str, Any]]]:
        """*findings* less the settled ones: neither written open nor routed (pure)."""

        def _kept(item: Mapping[str, Any]) -> bool:
            fields = fields_of(item)
            return fields is None or str(fields["external_id"]) not in self.external_ids

        return {d: [i for i in items if _kept(i)] if d in self.keys else items for d, items in findings.items()}


async def _case_products(
    db: AsyncSession, organization_id: uuid.UUID, provider: str, external_ids: Iterable[str]
) -> tuple[dict[str, list[Products]], dict[str, Any]]:
    """Per signal key, the products and fixes of the patch cases it is on, and what the sources state on them."""
    from app.models.ctem_case import CtemCase
    from app.models.ctem_signal import CtemSignal as S
    from app.services.ctem.assets.case_versions import flaws_of_cases, patch_products, same_flaw

    cases: dict[uuid.UUID, Products] = {}
    flaws: dict[uuid.UUID, Any] = {}
    out: dict[str, list[Products]] = {}
    stated: dict[str, list[Any]] = {}
    for batch in _batches(e for e in external_ids if e):
        found = (
            await db.execute(
                select(S.source_external_id, S.case_id).where(
                    S.organization_id == organization_id,
                    S.source_provider == provider,
                    S.source_external_id.in_(batch),
                    S.case_id.is_not(None),
                )
            )
        ).all()
        for ids in _batches(c for _e, c in found if c not in cases):
            rows = await db.execute(select(CtemCase).where(CtemCase.id.in_(ids)))
            read = list(rows.scalars().all())
            cases.update({c.id: patch_products(c) for c in read})
            flaws.update(await flaws_of_cases(db, read))
        for external_id, case_id in found:
            if products := cases.get(case_id):
                out.setdefault(str(external_id), []).append(products)
                stated.setdefault(str(external_id), []).append(flaws[case_id])
    return out, {key: same_flaw(found) for key, found in stated.items()}


async def settled_of_read(
    db: AsyncSession,
    findings: Mapping[str, list[dict[str, Any]]],
    *,
    organization_id: uuid.UUID,
    provider: str,
    integration_id: str | None,
    fields_of: FieldsOf,
    trigger_path: str,
    activity: Mapping[str, DeviceActivity] | None = None,
) -> SettledRead:
    """The findings on replaced records that a read (per device id, each read whole) settles, asked before it is written.

    Both the ones it still lists and the ones stored: the first are not written nor routed, all are stored fixed. A
    read of no replaced record costs one statement per :data:`BATCH` devices.
    """
    from app.models.exposure_finding import ExposureFinding as F
    from app.services.exposure_findings import provider_key, provider_keys, rows_of_read

    out = SettledRead()
    key = provider_key(provider)
    records = await _records(db, organization_id, ((key, str(device)) for device in findings))
    if not records.replaced:
        return out
    old_ids = {e for _p, e in records.replaced}
    current_ids = {e for ids in records.current.values() for e in ids}
    now_listed, _keys = rows_of_read(
        {d: findings[d] for d in findings if str(d) in old_ids | current_ids}, fields_of, trigger_path=trigger_path
    )
    asked: dict[Ref, list[OldFinding]] = {}
    for batch in _batches(sorted(old_ids)):
        stored = await db.execute(
            select(
                F.asset_key, F.finding_key, F.external_id, F.software_vendor, F.software_product, F.other_issues
            ).where(
                F.organization_id == organization_id,
                F.source_provider.in_(provider_keys([key])),
                F.integration_id == str(integration_id or "").lower()[:64],
                F.asset_key.in_(batch),
            )
        )
        for asset_key, finding_key, external_id, vendor, product, others in stored.all():
            ref = Ref(key, str(asset_key), str(finding_key))
            asked[ref] = [OldFinding(ref, str(external_id or ""), str(vendor or ""), str(product or ""))]
            for issue_id, facts in (others or {}).items():  # #6859: settled when every issue behind it is
                named = (str(facts.get(name) or "") for name in ("software_vendor", "software_product"))
                asked[ref].append(OldFinding(ref, issue_id, *named))
    for device in old_ids & set(now_listed):
        read: dict[Ref, list[OldFinding]] = {}
        for row in now_listed[device]:
            ref = Ref(key, device, row.finding_key)
            old = OldFinding(ref, row.external_id, row.software_vendor, row.software_product)
            read.setdefault(ref, []).append(old)
        asked.update(read)
    every = [f for listed in asked.values() for f in listed]
    products, flaws = await _case_products(db, organization_id, provider, (f.external_id for f in every))
    judged = await _judge_all(
        db,
        organization_id,
        every,
        records,
        products_of=lambda f: products.get(f.external_id, ()),
        flaw_of=lambda f: flaws.get(f.external_id),
        listed={d: {r.finding_key for r in now_listed[d]} for d in current_ids & set(now_listed)},
        activity=activity,
    )
    for ref, same in asked.items():
        # Two products of one device may share a CVE: the one row they have is settled when both are.
        found = [judged[f] for f in same if f in judged]
        if len(found) != len(same) or not all(j.settled for j in found):
            continue
        out.keys.setdefault(ref.asset_key, set()).add(ref.finding_key)
        out.external_ids |= {f.external_id for f in same if f.external_id}
        if all(j.why == BY_ASSESSMENT for j in found):
            out.assessed.setdefault(ref.asset_key, set()).add(ref.finding_key.upper())
    return out


@dataclass(frozen=True)
class CurrentFinding:
    """A stored finding as the computer's current record makes it: the row to read, and why when it is not its own."""

    #: The finding itself, or the one the current record holds in its place.
    row: Any
    judgement: Judgement | None = None

    @property
    def open(self) -> bool:
        """Whether the computer is still exposed to it: a stored fix stands, an open one stands until it is settled."""
        return bool(self.row.state == "open" and not (self.judgement and self.judgement.settled))


async def current_findings(
    db: AsyncSession, organization_id: uuid.UUID, rows: Sequence[Any], products: Products, flaw: Any = None
) -> list[CurrentFinding]:
    """Stored findings (``ExposureFinding`` *rows*, one answer each, in order), judged on their current record.

    *products* and *flaw* are those of the case (``patch_products``, ``flaw_of_case``).
    A finding of a replaced record that the current one holds too is answered by the current record's own.
    """
    from app.models.exposure_finding import ExposureFinding as F
    from app.services.exposure_findings import provider_key, provider_keys

    def _ref(row: Any) -> Ref:
        return Ref(provider_key(row.source_provider), str(row.asset_key or ""), str(row.finding_key or ""))

    records = await _records(db, organization_id, (_ref(r)[:2] for r in rows))
    if not records.replaced:
        return [CurrentFinding(r) for r in rows]
    asked = [
        OldFinding(_ref(r), str(r.external_id or ""), str(r.software_vendor or ""), str(r.software_product or ""))
        for r in rows
    ]
    judged = await _judge_all(
        db,
        organization_id,
        asked,
        records,
        products_of=lambda _f: (products,),
        flaw_of=lambda _f: flaw,
        show_versions=True,
    )
    held = {(j.held_by, f.ref.finding_key): f.ref.provider for f, j in judged.items() if j.held_by}
    twins: dict[tuple[str, str], Any] = {}
    if held:
        found = await db.execute(
            select(F).where(
                F.organization_id == organization_id,
                F.source_provider.in_(provider_keys(set(held.values()))),
                F.asset_key.in_(sorted({record for record, _key in held})),
                F.finding_key.in_(sorted({key for _record, key in held})),
                F.state == "open",
            )
        )
        twins = {(str(t.asset_key), str(t.finding_key)): t for t in found.scalars().all()}
    out: list[CurrentFinding] = []
    for row, finding in zip(rows, asked, strict=True):
        judgement = judged.get(finding)
        twin = twins.get((judgement.held_by, finding.ref.finding_key)) if judgement else None
        out.append(CurrentFinding(row, judgement) if twin is None else CurrentFinding(twin))
    return out
