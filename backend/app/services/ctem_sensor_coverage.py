# SPDX-License-Identifier: Apache-2.0
"""Blind spots of the EDR fleet: inventory devices no sensor reports (#3927 slice 4b).

The EDR sources of the inventory (every source the integration catalog types ``edr``, :func:`edr_sources`)
write one record per device their sensor reports, with its ``last_seen_at``. A host
of the inventory that none of them reports is a device the estate cannot see from the
inside: its vulnerabilities, its alerts and its containment all depend on a sensor that is
not there. This evaluation records one ``blind_spot`` signal per such device:

- ``no_sensor``: no record of an EDR source belongs to the device's canonical asset;
- ``sensor_silent``: an EDR record belongs to it, but none was seen within the profile's
  ``attack_surface.stale_after_days`` (the threshold of the inventory evaluation);
- ``merge_candidate`` (#6395): no EDR record belongs to the device's canonical asset, but one of its
  ``possible_matches`` (a strong-key match the identity engine refused, or a shared IP or MAC address on the
  same name) holds an EDR sensor active within the threshold; or (#6616) its own EDR record is silent and a
  possible match on its serial or device id holds the active record that replaced it (a re-enrolled laptop).
  One endpoint kept as two assets (an Intune record and a Defender record with different Entra device ids)
  is a reconciliation question, never a blind spot: "not merged" is not "not covered".

It runs with the daily inventory evaluation (``ctem_inventory_staleness``), once the
inventory was evaluated whole, and only when at least one EDR source holds records: an
organization with no EDR source connected would read every host as a blind spot. The
source ``xtm_one:pass`` of path 12 is off by default (new after #2436, it mirrors no
default-on source): it records nothing until an administrator includes it.

#6397: a finding is not recorded when a person already settled the device (``retired``: a lifecycle tag, or
its EDR record excluded from its sync; ``closed_not_relevant``: its latest case on any path was closed
``not_relevant`` and no source has seen it since), nor when every device-reported source of a ``no_sensor``
device is past the threshold (``no_sensor_offline``: the stale-asset path owns it).

Each finding goes through ``ctem_signals.record_signal`` like every other source; the
dedupe key is the canonical asset (or the record when the identity engine did not match
it yet), so several records of one device raise one signal.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.services import source_types

logger = logging.getLogger(__name__)

#: The source of this evaluation in ``ctem_signal_sources.PATH_SOURCES``.
PROVIDER = "xtm_one"
KIND = "pass"
PATH = "blind_spot"
#: The asset category of a device that carries a sensor (OpenAEV's taxonomy).
DEVICE_CATEGORY = "host"
#: Device records one evaluation reads at most; the rest is counted as ``truncated``.
MAX_RECORDS = 20_000
#: Records read per page (keyset on the record id) and recorded per commit. #6834: the deadline is checked and the
#: position kept between two pages, never inside one, so a page stays well under the grace of a background pass.
PAGE_SIZE = 100
#: Identity keys of a record copied into ``evidence.assets`` so a case member matches the device.
_IDENTITY_FIELDS: tuple[str, ...] = ("hostname", "fqdn", "serial", "device_id")
#: #6395: the finding of a device whose possible match carries an active EDR sensor.
MERGE_CANDIDATE = "merge_candidate"
#: #6395: possible-match kinds that only count with the same name on both assets (shared, recycled, translated).
_NAME_BOUND_KINDS: frozenset[str] = frozenset({"ip", "name"})
#: #6616: how long an EDR's old record of a device may still check in once its new one is in the inventory (a
#: sync's delay); longer than that, the two records are two machines sharing an id (a clone), not one replaced.
REPLACED_WITHIN = timedelta(days=1)


def edr_sources() -> tuple[str, ...]:
    """The inventory sources whose records are a sensor reporting the device: every source declared an EDR."""
    return source_types.sources_typed(source_types.EDR)


def _aware(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


#: A device whose EDR checks in with a silent sensor of unknown last activity (#5617), in a sensor map.
SILENT: Any = object()


def sensor_activity(fields: Any, check_in: datetime | None) -> tuple[datetime | None, bool]:
    """``(last sensor activity, silent)`` of an EDR record (#5617).

    An EDR's ``last_seen`` is a check-in (a heartbeat). A record whose ``sensor_status`` is ``silent``
    (Defender ``NoSensorData``) checks in but sends no activity: its activity is ``sensor_active_at``
    when known, else unknown (``None``), never the check-in. Any other record: the check-in.
    """
    data = fields if isinstance(fields, dict) else {}
    if str(data.get("sensor_status") or "").lower() != "silent":
        return _aware(check_in), False
    raw = str(data.get("sensor_active_at") or "").strip()
    try:
        return (_aware(datetime.fromisoformat(raw)) if raw else None), True
    except ValueError:
        return None, True


def latest_activity(rows: Any) -> tuple[dict[Any, datetime | None], set[Any]]:
    """From ``(key, fields, last_seen_at)`` rows: the latest sensor activity per key, and the keys whose
    every record is a silent sensor of unknown activity (#5617)."""
    latest: dict[Any, datetime | None] = {}
    silent: dict[Any, bool] = {}
    for key, fields, check_in in rows:
        at, is_silent = sensor_activity(fields, check_in)
        unknown = is_silent and at is None
        silent[key] = silent.get(key, True) and unknown
        if at is not None:
            before = latest.get(key)
            latest[key] = at if before is None else max(before, at)
        else:
            latest.setdefault(key, None)
    return latest, {k for k, v in silent.items() if v}


def device_key(record: Any) -> str:
    """The device a record belongs to: its canonical asset, else the record itself (not matched yet)."""
    return f"asset:{record.asset_id}" if record.asset_id else f"record:{record.id}"


def active_match(matches: Any, limit: datetime) -> dict[str, Any] | None:
    """#6395: the freshest of *matches* whose EDR sensor is active since *limit* (pure), else ``None``.

    A match maps ``sensor`` to its latest sensor activity: ``SILENT`` (a silent sensor of unknown activity)
    and an activity before *limit* are not active; ``None`` (an EDR record with no date) is, as in
    :func:`findings`, where an EDR record with no date is never silent.
    """
    best: dict[str, Any] | None = None
    best_at: datetime | None = None
    for match in matches or ():
        value = match.get("sensor")
        if value is SILENT:
            continue
        at = _aware(value)
        if at is not None and at < limit:
            continue
        if best is None or (at is not None and (best_at is None or at > best_at)):
            best, best_at = match, at
    return best


def replacing_match(matches: Any, limit: datetime) -> dict[str, Any] | None:
    """#6616 (pure): the possible match whose active sensor replaced the device's own silent one, else ``None``.

    Only a serial or a device id names the same machine here, never a MAC address, a name or an IP, and only a
    sensor with a dated activity since *limit*. ``shared`` holds, per EDR source listing both assets, ``(the
    device's own latest check-in, when the match's record entered the inventory)``: records that reported side
    by side are two live machines cloned with one id, and the silent one stays a silent sensor. An own record
    with no check-in date proves nothing, so it does too.
    """
    from app.services.inventory.asset_identity import DEVICE_ID_KINDS

    def replaced(own: datetime | None, since: datetime | None) -> bool:
        return own is not None and since is not None and own < limit and own <= since + REPLACED_WITHIN

    return active_match(
        [
            m
            for m in matches or ()
            if m.get("kind") in DEVICE_ID_KINDS
            and isinstance(m.get("sensor"), datetime)
            and all(replaced(_aware(own), _aware(since)) for own, since in m.get("shared") or ())
        ],
        limit,
    )


def merge_evidence(record: Any, match: dict[str, Any]) -> dict[str, Any]:
    """#6395: what a ``merge_candidate`` finding names: both assets and the key that matched them."""
    seen = _aware(match.get("sensor"))
    return {
        "own_asset_id": str(record.asset_id),
        "matched_asset_id": str(match.get("asset_id") or ""),
        "matched_kind": str(match.get("kind") or ""),
        "matched_value": str(match.get("value") or "")[:300],
        "matched_sensor_last_seen_at": seen.isoformat() if seen is not None else None,
    }


def findings(
    records: list[Any],
    sensor_seen: dict[str, datetime | None],
    *,
    now: datetime,
    stale_days: int,
    done: set[str] | None = None,
    matches: dict[str, list[dict[str, Any]]] | None = None,
) -> list[tuple[Any, str, dict[str, Any]]]:
    """The ``(record, detail, evidence)`` blind spots among the device *records* (pure).

    *sensor_seen* maps a :func:`device_key` to the latest ``last_seen_at`` of an EDR record of
    that device (``None``: an EDR record with no date); a key absent means no sensor at all.
    *done* holds the devices already judged in this evaluation and is updated: one finding per device.
    A device mapped to ``SILENT`` checks in with a silent sensor of unknown last activity (#5617).
    *matches* (#6395) maps a device key to its possible matches holding an EDR record
    (``{asset_id, kind, value, sensor}``): a device with no sensor of its own whose match has an active
    sensor raises ``merge_candidate``, never ``no_sensor``; one whose own sensor is silent raises it only
    for a :func:`replacing_match` (#6616), else ``sensor_silent``.
    """
    limit = now - timedelta(days=stale_days)
    sensors = edr_sources()
    evidence: dict[str, Any]
    judged = done if done is not None else set()
    out: list[tuple[Any, str, dict[str, Any]]] = []
    for record in records:
        key = device_key(record)
        if key in judged:
            continue
        judged.add(key)
        if str(record.source or "").lower() in sensors:
            # The device's freshest EDR activity (another sensor of the device may report), else the record's own.
            own, own_silent = sensor_activity(getattr(record, "fields", None), record.last_seen_at)
            value = sensor_seen.get(key, SILENT if own_silent and own is None else own)
            present = True
        else:
            present = key in sensor_seen
            value = sensor_seen.get(key)
        quiet = value is SILENT
        seen: datetime | None = None if quiet else _aware(value)
        if not present:
            match = active_match((matches or {}).get(key), limit) if record.asset_id else None
            if match is not None:
                # #6395: the device's sensor reports under another asset the identity engine kept apart.
                out.append((record, MERGE_CANDIDATE, merge_evidence(record, match)))
                continue
            out.append((record, "no_sensor", {"sensors": list(sensors)}))
            continue
        if (quiet or (seen is not None and seen < limit)) and record.asset_id:
            match = replacing_match((matches or {}).get(key), limit)
            if match is not None:
                # #6616: the silent record is the device's old enrolment, its sensor reports under the new one.
                own_seen = seen.isoformat() if seen is not None else None
                evidence = {**merge_evidence(record, match), "own_sensor_last_seen_at": own_seen}
                out.append((record, MERGE_CANDIDATE, evidence))
                continue
        if quiet:
            # #5617: the EDR still sees the device check in, but its sensor sends no activity.
            check_in = _aware(getattr(record, "last_seen_at", None))
            evidence = {"sensor_status": "silent"}
            if check_in is not None:
                evidence["check_in_at"] = check_in.isoformat()
            out.append((record, "sensor_silent", evidence))
            continue
        if seen is not None and seen < limit:
            days = max(stale_days, (now - seen).days)
            out.append((record, "sensor_silent", {"sensor_last_seen_at": seen.isoformat(), "days_silent": days}))
    return out


def reason(detail: str, evidence: dict[str, Any], stale_days: int) -> str:
    """The plain sentence of a finding, as the case lists it."""
    if detail == "no_sensor":
        return "no EDR sensor reports this device"
    if detail == MERGE_CANDIDATE:
        kind = evidence.get("matched_kind") or "key"
        return (
            f"an EDR sensor reports a possible duplicate of this device (same {kind}), "
            "kept apart by the inventory: merge or split the two records"
        )
    if evidence.get("sensor_status") == "silent" and "days_silent" not in evidence:
        return "the EDR still sees this device check in, but its sensor sends no activity"
    return (
        f"its EDR sensor has not reported for {evidence.get('days_silent', stale_days)} days (threshold {stale_days})"
    )


def identity_keys(record: Any) -> list[str]:
    """The record's name and identity keys, so the case member matches every record of the device."""
    fields = record.fields if isinstance(getattr(record, "fields", None), dict) else {}
    keys = [str(record.name or "")]
    keys.extend(str(fields.get(f) or "") for f in _IDENTITY_FIELDS)
    return list(dict.fromkeys(k.strip() for k in keys if k and k.strip()))


async def _edr_present(db: AsyncSession, organization_id: uuid.UUID) -> bool:
    from app.models.organization_asset_record import OrganizationAssetRecord

    found = (
        await db.execute(
            select(OrganizationAssetRecord.id)
            .where(
                OrganizationAssetRecord.organization_id == organization_id,
                func.lower(OrganizationAssetRecord.source).in_(edr_sources()),
            )
            .limit(1)
        )
    ).first()
    return found is not None


async def _read_devices(db: AsyncSession, organization_id: uuid.UUID, after: uuid.UUID | None, size: int) -> list[Any]:
    from app.models.organization_asset_record import OrganizationAssetRecord

    query = select(OrganizationAssetRecord).where(
        OrganizationAssetRecord.organization_id == organization_id,
        OrganizationAssetRecord.category == DEVICE_CATEGORY,
    )
    if after is not None:
        query = query.where(OrganizationAssetRecord.id > after)
    return list((await db.execute(query.order_by(OrganizationAssetRecord.id).limit(size))).scalars())


async def _judged(db: AsyncSession, organization_id: uuid.UUID, upto: uuid.UUID, at: datetime) -> set[str]:
    """#6834: the devices an evaluation started at *at* judged up to the record *upto*, read back on a resume.

    A record created since *at* may have been inserted behind the position with nobody judging it: it does not
    count, so another record of its device is still judged (at worst twice, on one dedupe key; never skipped).
    """
    from app.models.organization_asset_record import OrganizationAssetRecord as Rec

    rows = await db.execute(
        select(Rec.id, Rec.asset_id).where(
            Rec.organization_id == organization_id,
            Rec.category == DEVICE_CATEGORY,
            Rec.id <= upto,
            Rec.created_at <= at,
        )
    )
    return {device_key(row) for row in rows.all()}


async def _sensor_seen(db: AsyncSession, organization_id: uuid.UUID, records: list[Any]) -> dict[str, datetime | None]:
    """The latest EDR sensor activity per canonical asset of *records* (an EDR record with no date: ``None``).

    #5617: a silent sensor's check-in is never its activity; a device whose EDR records are all silent
    sensors of unknown activity maps to ``SILENT`` (``findings`` raises ``sensor_silent`` for it).
    """
    from app.models.organization_asset_record import OrganizationAssetRecord

    asset_ids = list({r.asset_id for r in records if r.asset_id})
    if not asset_ids:
        return {}
    rows = (
        await db.execute(
            select(
                OrganizationAssetRecord.asset_id, OrganizationAssetRecord.fields, OrganizationAssetRecord.last_seen_at
            ).where(
                OrganizationAssetRecord.organization_id == organization_id,
                OrganizationAssetRecord.asset_id.in_(asset_ids),
                func.lower(OrganizationAssetRecord.source).in_(edr_sources()),
            )
        )
    ).all()
    latest, silent = latest_activity((f"asset:{asset_id}", fields, seen) for asset_id, fields, seen in rows)
    return {key: (SILENT if key in silent else at) for key, at in latest.items()}


#: #6397: the resolution a person gave a device's case that a later pass must not undo on unchanged facts.
NOT_RELEVANT = "not_relevant"
#: #6397: subjects read per query when the pass looks up the devices' earlier cases.
_SETTLED_CHUNK = 500


def settled_reason(
    record: Any,
    detail: str,
    *,
    closed_at: datetime | None,
    freshest: datetime | None,
    excluded_edr: bool,
) -> str | None:
    """#6397 (pure): why a finding on *record* is not recorded, else ``None``.

    ``retired``: the record carries a lifecycle tag, or (``no_sensor`` only) the device's EDR record was
    excluded from its sync by a person (*excluded_edr*): the device is retired for coverage, never "no sensor".
    ``closed_not_relevant``: the device's latest case on any path was closed ``not_relevant`` at *closed_at*
    and no source has seen the device since (*freshest*, its freshest sighting, not after the close). A new
    sighting after the close raises again.
    """
    from app.services.ctem_inventory_staleness import _lifecycle_ended

    if _lifecycle_ended(record):
        return "retired"
    if detail == "no_sensor" and excluded_edr:
        return "retired"
    close = _aware(closed_at)
    if close is None:
        return None
    seen = _aware(freshest)
    if seen is None or seen <= close:
        return "closed_not_relevant"
    return None


async def _settled(
    db: AsyncSession, organization_id: uuid.UUID, found: list[tuple[Any, str, dict[str, Any]]]
) -> dict[str, str]:
    """#6397: device key -> :func:`settled_reason` of the findings a person already settled.

    Reads the cases of the devices' names (subject ``asset``, any trigger path), the devices' freshest
    sighting across every record, and the EDR syncs' exclusions. An unreadable read settles nothing.
    """
    if not found:
        return {}
    from app.models.ctem_case import CLOSED_STATES, CtemCase
    from app.models.ctem_signal import CtemSignal
    from app.models.organization_asset_record import OrganizationAssetRecord as Rec
    from app.models.organization_profile import OrganizationContextSync
    from app.services.inventory.rows import name_key

    sensors = edr_sources()
    names = sorted({name_key(r.name) for r, _d, _e in found if r.name})
    try:
        latest: dict[str, tuple[datetime, bool]] = {}
        edr_refs: dict[str, set[tuple[str, str, str]]] = {}
        for start in range(0, len(names), _SETTLED_CHUNK):
            chunk = names[start : start + _SETTLED_CHUNK]
            rows = await db.execute(
                select(
                    func.lower(CtemSignal.subject_ref),
                    CtemSignal.evidence,
                    CtemCase.state,
                    CtemCase.resolution_kind,
                    CtemCase.state_since,
                )
                .outerjoin(CtemCase, CtemCase.id == CtemSignal.case_id)
                .where(
                    CtemSignal.organization_id == organization_id,
                    CtemSignal.subject_kind == "asset",
                    func.lower(CtemSignal.subject_ref).in_(chunk),
                )
            )
            for ref, evidence, state, resolution, since in rows.all():
                subject = name_key(ref)
                facts = evidence if isinstance(evidence, dict) else {}
                source = str(facts.get("source") or "").lower()
                # The record's own source id (``external_id``) is what a person excludes from a sync: a
                # signal written before it was kept in the evidence cannot prove an exclusion.
                if source in sensors and facts.get("record_id") and facts.get("external_id"):
                    edr_refs.setdefault(subject, set()).add(
                        (source, str(facts["record_id"]), str(facts["external_id"]))
                    )
                at = _aware(since)
                if state is None or at is None:
                    continue
                closed = state in CLOSED_STATES and resolution == NOT_RELEVANT
                if subject not in latest or at > latest[subject][0]:
                    latest[subject] = (at, closed)
        asset_ids = list({r.asset_id for r, _d, _e in found if r.asset_id})
        freshest: dict[str, datetime | None] = {}
        for start in range(0, len(asset_ids), _SETTLED_CHUNK):
            rows = await db.execute(
                select(Rec.asset_id, func.max(Rec.last_seen_at))
                .where(
                    Rec.organization_id == organization_id, Rec.asset_id.in_(asset_ids[start : start + _SETTLED_CHUNK])
                )
                .group_by(Rec.asset_id)
            )
            for asset_id, seen in rows.all():
                freshest[f"asset:{asset_id}"] = seen
        excluded_ids: set[tuple[str, str]] = set()
        gone: set[str] = set()
        wanted = {rid for refs in edr_refs.values() for _s, rid, _x in refs}
        if wanted:
            syncs = await db.execute(
                select(OrganizationContextSync.source, OrganizationContextSync.excluded_external_ids)
            )
            excluded_ids = {
                (str(s or "").lower(), str(x)) for s, ids in syncs.all() if isinstance(ids, list) for x in ids if x
            }
            ids = []
            for rid in wanted:
                try:
                    ids.append(uuid.UUID(rid))
                except ValueError:
                    continue
            present = (
                {str(i) for (i,) in (await db.execute(select(Rec.id).where(Rec.id.in_(ids)))).all()} if ids else set()
            )
            gone = wanted - present
    except Exception:
        logger.warning("CTEM sensor coverage: the earlier cases of %s are unreadable", organization_id, exc_info=True)
        return {}
    out: dict[str, str] = {}
    for record, detail, _evidence in found:
        key = device_key(record)
        subject = name_key(record.name)
        close = latest.get(subject)
        excluded = any(rid in gone and (src, ext) in excluded_ids for src, rid, ext in edr_refs.get(subject, ()))
        why = settled_reason(
            record,
            detail,
            closed_at=close[0] if close and close[1] else None,
            freshest=freshest.get(key, record.last_seen_at),
            excluded_edr=excluded,
        )
        if why:
            out[key] = why
    return out


async def _record_names(
    db: AsyncSession, organization_id: uuid.UUID, asset_ids: set[uuid.UUID]
) -> dict[uuid.UUID, set[str]]:
    """#6616: every name and hostname the records of each of *asset_ids* go by, normalised as identity does."""
    from app.models.organization_asset_record import OrganizationAssetRecord as Rec
    from app.services.inventory.asset_identity import host_names

    out: dict[uuid.UUID, set[str]] = {}
    if not asset_ids:
        return out
    rows = await db.execute(
        select(Rec.asset_id, Rec.name, Rec.fields["hostname"]).where(
            Rec.organization_id == organization_id, Rec.asset_id.in_(sorted(asset_ids))
        )
    )
    for asset_id, name, hostname in rows.all():
        out.setdefault(asset_id, set()).update(host_names(name, hostname))
    return out


async def replacing_sensors(
    db: AsyncSession, organization_id: uuid.UUID, asset_ids: list[uuid.UUID]
) -> dict[str, list[dict[str, Any]]]:
    """#6616: the :func:`match_sensors` of *asset_ids* (devices with an EDR record of their own) on a serial or a
    device id, each with ``shared``, what :func:`replacing_match` tells an old enrolment from a clone by."""
    from app.models.organization_asset_record import OrganizationAssetRecord as Rec
    from app.services.inventory.asset_identity import DEVICE_ID_KINDS

    found = {
        key: kept
        for key, matches in (await match_sensors(db, organization_id, asset_ids)).items()
        if (kept := [m for m in matches if m["kind"] in DEVICE_ID_KINDS])
    }
    if not found:
        return {}
    sensors = edr_sources()
    ids = {key.removeprefix("asset:") for key in found} | {m["asset_id"] for kept in found.values() for m in kept}
    rows = await db.execute(
        select(Rec.asset_id, func.lower(Rec.source), Rec.last_seen_at, Rec.created_at).where(
            Rec.organization_id == organization_id,
            Rec.asset_id.in_([uuid.UUID(i) for i in sorted(ids)]),
            func.lower(Rec.source).in_(sensors),
        )
    )
    check_in: dict[tuple[str, str], datetime | None] = {}
    since: dict[tuple[str, str], datetime] = {}
    for asset_id, source, seen, created in rows.all():
        held = (str(asset_id), str(source))
        dates = [d for d in (check_in.get(held), _aware(seen)) if d is not None]
        check_in[held] = max(dates) if dates else None
        since[held] = min(since.get(held, created), created)
    for key, kept in found.items():
        own = key.removeprefix("asset:")
        for match in kept:
            match["shared"] = [
                (check_in[(own, source)], since[(match["asset_id"], source)])
                for source in sensors
                if (own, source) in check_in and (match["asset_id"], source) in since
            ]
    return found


def _host_key(name: Any) -> str:
    """An asset's *name* as the possible-match hints compare it (a host name, whatever its spelling), else as it is."""
    from app.services.inventory.asset_identity import normalize_identifier

    return normalize_identifier("hostname", name) or str(name or "")


async def match_sensors(
    db: AsyncSession, organization_id: uuid.UUID, asset_ids: list[uuid.UUID]
) -> dict[str, list[dict[str, Any]]]:
    """#6395: ``asset:<id>`` -> the possible matches of *asset_ids* that hold an EDR record, each
    ``{asset_id, kind, value, sensor}`` (``sensor``: the latest sensor activity, ``SILENT`` or ``None``).

    A strong-key match the identity engine refused (a hostname vetoed by two device ids, a serial one source
    lists twice) counts alone; a shared IP (or a name hint) counts only when both assets carry the same name
    (:func:`_host_key`: ``MacBook Pro de Jean`` is ``MacBook-Pro-de-Jean``), never on a shared address. A shared
    MAC address (#6616), whatever refused it, counts only when a record of each asset goes by one same name: two
    laptops behind one dock share its address, and an asset holding a renamed laptop's old and new records shows
    only one of its names.
    """
    from app.models.organization_asset import OrganizationAsset
    from app.models.organization_asset_record import OrganizationAssetRecord
    from app.services.inventory.asset_identity import NO_DEVICE_IDS

    if not asset_ids:
        return {}
    rows = (
        await db.execute(
            select(OrganizationAsset.id, OrganizationAsset.name_key, OrganizationAsset.possible_matches).where(
                OrganizationAsset.organization_id == organization_id,
                OrganizationAsset.id.in_(asset_ids),
            )
        )
    ).all()
    hints: dict[uuid.UUID, tuple[str, list[dict[str, Any]]]] = {}
    wanted: set[str] = set()
    for asset_id, name, possible in rows:
        kept = [h for h in (possible or []) if isinstance(h, dict) and h.get("with") and h.get("kind")]
        # A store an older release built may still name unrelated machines on the null device id (#6616).
        kept = [h for h in kept if h.get("value") not in NO_DEVICE_IDS]
        if kept:
            hints[asset_id] = (_host_key(name), kept)
            wanted.update(str(h["with"]) for h in kept)
    if not wanted:
        return {}
    others = (
        await db.execute(
            select(OrganizationAsset.canonical_key, OrganizationAsset.id, OrganizationAsset.name_key).where(
                OrganizationAsset.organization_id == organization_id,
                OrganizationAsset.canonical_key.in_(sorted(wanted)),
            )
        )
    ).all()
    by_key = {str(key): (other_id, _host_key(name)) for key, other_id, name in others}
    if not by_key:
        return {}
    edr = (
        await db.execute(
            select(
                OrganizationAssetRecord.asset_id, OrganizationAssetRecord.fields, OrganizationAssetRecord.last_seen_at
            ).where(
                OrganizationAssetRecord.organization_id == organization_id,
                OrganizationAssetRecord.asset_id.in_([other_id for other_id, _n in by_key.values()]),
                func.lower(OrganizationAssetRecord.source).in_(edr_sources()),
            )
        )
    ).all()
    latest, silent = latest_activity(edr)
    on_mac = {
        asset_id: [other[0] for h in kept if h["kind"] == "mac" and (other := by_key.get(str(h["with"])))]
        for asset_id, (_name, kept) in hints.items()
    }
    names = await _record_names(
        db,
        organization_id,
        {a for own, others in on_mac.items() for other in others if other in latest for a in (own, other)},
    )
    out: dict[str, list[dict[str, Any]]] = {}
    for asset_id, (name, kept) in hints.items():
        for hint in kept:
            other = by_key.get(str(hint["with"]))
            if other is None or other[0] == asset_id or other[0] not in latest:
                continue
            kind = str(hint["kind"])
            if kind in _NAME_BOUND_KINDS and not (name and name == other[1]):
                continue  # a shared address (or name hint) alone is no proof of one machine
            if kind == "mac" and not (names.get(asset_id, set()) & names.get(other[0], set())):
                continue  # #6616: two machines behind one dock or adapter
            sensor = SILENT if other[0] in silent else latest[other[0]]
            item = {"asset_id": str(other[0]), "kind": kind, "value": str(hint.get("value") or ""), "sensor": sensor}
            out.setdefault(f"asset:{asset_id}", []).append(item)
    return out


def _unsensored(records: list[Any], sensor_seen: dict[str, datetime | None]) -> list[uuid.UUID]:
    """#6395: the canonical assets of the non-EDR *records* no EDR record of their own reports."""
    sensors = edr_sources()
    return list(
        {
            r.asset_id
            for r in records
            if r.asset_id and str(r.source or "").lower() not in sensors and device_key(r) not in sensor_seen
        }
    )


def _silenced(records: list[Any], sensor_seen: dict[str, datetime | None], limit: datetime) -> list[uuid.UUID]:
    """#6616: the canonical assets of *records* whose own EDR sensor is silent since before *limit*."""
    out: set[uuid.UUID] = set()
    for record in records:
        value = sensor_seen.get(device_key(record))
        if (
            record.asset_id
            and value is not None
            and (value is SILENT or active_match([{"sensor": value}], limit) is None)
        ):
            out.add(record.asset_id)
    return list(out)


async def evaluate(
    db: AsyncSession,
    *,
    organization_id: uuid.UUID,
    profile: Any,
    stale_days: int,
    now: datetime | None = None,
    deadline: float | None = None,
    resume: dict[str, Any] | None = None,
    keep: Callable[[dict[str, Any]], Awaitable[None]] | None = None,
) -> dict[str, Any]:
    """Record the blind spots of the inventory's devices, committed page by page; the counts.

    #6834: past *deadline* (``time.monotonic()``) it stops between two pages and answers ``complete`` False. *keep*
    is given the position after each committed page (the last record id and the counts so far); *resume* is that
    position, so the next run goes on after the last page committed and judges each device once.
    """
    from app.services import ctem_case_loop, ctem_scope_gate_store, ctem_signals
    from app.services.ctem_inventory_staleness import _past
    from app.services.ctem_signal_sources import excluded_for, is_excluded

    at = now or datetime.now(UTC)
    if is_excluded(await excluded_for(db, organization_id, profile), PATH, PROVIDER, KIND):
        return {"recorded": 0, "skipped": "excluded"}
    if not await _edr_present(db, organization_id):
        return {"recorded": 0, "skipped": "no_edr_source"}
    from app.services.ctem_case_rescope import refused_premises

    counts = {
        "devices": 0,
        "no_sensor": 0,
        "sensor_silent": 0,
        MERGE_CANDIDATE: 0,
        "silent_everywhere": 0,
        "no_sensor_offline": 0,
        "closed_not_relevant": 0,
        "retired": 0,
        "recorded": 0,
    }
    done: set[str] = set()
    after: uuid.UUID | None = None
    truncated = False
    if resume:
        counts.update(resume["counts"])
        after = uuid.UUID(resume["after"])
        done = await _judged(db, organization_id, after, at)
    while True:
        if counts["devices"] >= MAX_RECORDS:
            truncated = True
            break
        if _past(deadline):
            return {**counts, "complete": False}
        size = min(PAGE_SIZE, MAX_RECORDS - counts["devices"])
        page = await _read_devices(db, organization_id, after, size)
        if not page:
            break
        counts["devices"] += len(page)
        seen = await _sensor_seen(db, organization_id, page)
        matches = await match_sensors(db, organization_id, _unsensored(page, seen))
        if silenced := _silenced(page, seen, at - timedelta(days=stale_days)):
            matches = {**matches, **await replacing_sensors(db, organization_id, silenced)}
        found = findings(page, seen, now=at, stale_days=stale_days, done=done, matches=matches)
        # #6397: a device a person retired or closed not_relevant, unseen since, is not raised again.
        settled = await _settled(db, organization_id, found)
        # #4803: a silent sensor whose device every other source stopped seeing too is not a coverage gap;
        # #6397: neither is a no_sensor device every device-reported source stopped seeing past the threshold.
        refused = await refused_premises(
            db,
            organization_id,
            [
                (f"{PATH}:{PROVIDER}:{detail}:{device_key(record)}", evidence, at)
                for record, detail, evidence in found
                if device_key(record) not in settled
            ],
            now=at,
            stale_days=stale_days,
        )
        pending = ctem_case_loop.PendingEvents()
        for record, detail, evidence in found:
            key = device_key(record)
            if key in settled:
                counts[settled[key]] += 1
                continue
            if f"{PATH}:{PROVIDER}:{detail}:{key}" in refused:
                counts["no_sensor_offline" if detail == "no_sensor" else "silent_everywhere"] += 1
                continue
            counts[detail] += 1
            signal, created = await ctem_signals.record_signal(
                db,
                organization_id=organization_id,
                signal=ctem_signals.SignalInput(
                    trigger_path=PATH,
                    source_provider=PROVIDER,
                    subject_kind="asset",
                    subject_ref=str(record.name)[:300],
                    lens="inside",
                    subject_label=f"{record.name}: {reason(detail, evidence, stale_days)}"[:300],
                    observed_at=at,
                    evidence={
                        **evidence,
                        "event": "sensor_coverage_gap",
                        "detail": detail,
                        "record_id": str(record.id),
                        "external_id": str(getattr(record, "external_id", None) or ""),
                        "source": str(record.source),
                        "assets": identity_keys(record),
                        ctem_signals.SOURCE_KEY_EVIDENCE: f"{PROVIDER}:{KIND}",
                    },
                    dedupe_key=f"{PATH}:{PROVIDER}:{detail}:{key}",
                ),
                recorded_via="listener",
                recorded_by=ctem_signals.SYSTEM_ACTOR,
                now=at,
            )
            events = await ctem_scope_gate_store.evaluate_after_record(db, signal, created=created)
            if events:
                pending.items.extend(events.items)
                pending.verticals |= events.verticals
                pending.frames.extend(events.frames)
            counts["recorded"] += 1
        after = page[-1].id
        await db.commit()
        await ctem_case_loop.publish_pending(pending)
        if keep is not None:
            await keep({"after": str(after), "counts": counts})
        if len(page) < size:
            break
    return {**counts, "truncated": truncated}
