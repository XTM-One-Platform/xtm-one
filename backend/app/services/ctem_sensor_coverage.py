# SPDX-License-Identifier: Apache-2.0
"""Blind spots of the EDR fleet: inventory devices no sensor reports (#3927 slice 4b).

The EDR sources of the inventory (Defender for Endpoint, CrowdStrike Falcon, SentinelOne,
Tanium) write one record per device their sensor reports, with its ``last_seen_at``. A host
of the inventory that none of them reports is a device the estate cannot see from the
inside: its vulnerabilities, its alerts and its containment all depend on a sensor that is
not there. This evaluation records one ``blind_spot`` signal per such device:

- ``no_sensor``: no record of an EDR source belongs to the device's canonical asset;
- ``sensor_silent``: an EDR record belongs to it, but none was seen within the profile's
  ``attack_surface.stale_after_days`` (the threshold of the inventory evaluation).

It runs with the daily inventory evaluation (``ctem_inventory_staleness``), once the
inventory was evaluated whole, and only when at least one EDR source holds records: an
organization with no EDR source connected would read every host as a blind spot. The
source ``xtm_one:pass`` of path 12 is off by default (new after #2436, it mirrors no
default-on source): it records nothing until an administrator includes it.

Each finding goes through ``ctem_signals.record_signal`` like every other source; the
dedupe key is the canonical asset (or the record when the identity engine did not match
it yet), so several records of one device raise one signal.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

#: The source of this evaluation in ``ctem_signal_sources.PATH_SOURCES``.
PROVIDER = "xtm_one"
KIND = "pass"
PATH = "blind_spot"
#: The inventory sources whose records are a sensor reporting the device.
EDR_SOURCES: tuple[str, ...] = ("defender", "crowdstrike", "sentinelone", "tanium")
#: The asset category of a device that carries a sensor (OpenAEV's taxonomy).
DEVICE_CATEGORY = "host"
#: Device records one evaluation reads at most; the rest is counted as ``truncated``.
MAX_RECORDS = 20_000
#: Records read per page (keyset on the record id) and recorded per commit.
PAGE_SIZE = 500
#: Identity keys of a record copied into ``evidence.assets`` so a case member matches the device.
_IDENTITY_FIELDS: tuple[str, ...] = ("hostname", "fqdn", "serial", "device_id")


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


def findings(
    records: list[Any],
    sensor_seen: dict[str, datetime | None],
    *,
    now: datetime,
    stale_days: int,
    done: set[str] | None = None,
) -> list[tuple[Any, str, dict[str, Any]]]:
    """The ``(record, detail, evidence)`` blind spots among the device *records* (pure).

    *sensor_seen* maps a :func:`device_key` to the latest ``last_seen_at`` of an EDR record of
    that device (``None``: an EDR record with no date); a key absent means no sensor at all.
    *done* holds the devices already judged in this evaluation and is updated: one finding per device.
    A device mapped to ``SILENT`` checks in with a silent sensor of unknown last activity (#5617).
    """
    limit = now - timedelta(days=stale_days)
    judged = done if done is not None else set()
    out: list[tuple[Any, str, dict[str, Any]]] = []
    for record in records:
        key = device_key(record)
        if key in judged:
            continue
        judged.add(key)
        if str(record.source or "").lower() in EDR_SOURCES:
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
            out.append((record, "no_sensor", {"sensors": list(EDR_SOURCES)}))
            continue
        if quiet:
            # #5617: the EDR still sees the device check in, but its sensor sends no activity.
            check_in = _aware(getattr(record, "last_seen_at", None))
            evidence: dict[str, Any] = {"sensor_status": "silent"}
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
                func.lower(OrganizationAssetRecord.source).in_(EDR_SOURCES),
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
                func.lower(OrganizationAssetRecord.source).in_(EDR_SOURCES),
            )
        )
    ).all()
    latest, silent = latest_activity((f"asset:{asset_id}", fields, seen) for asset_id, fields, seen in rows)
    return {key: (SILENT if key in silent else at) for key, at in latest.items()}


async def evaluate(
    db: AsyncSession,
    *,
    organization_id: uuid.UUID,
    profile: Any,
    stale_days: int,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Record the blind spots of the inventory's devices, committed page by page; the counts."""
    from app.services import (ctem_case_loop, ctem_scope_gate_store,
                              ctem_signals)
    from app.services.ctem_signal_sources import excluded_for, is_excluded

    at = now or datetime.now(UTC)
    if is_excluded(await excluded_for(db, organization_id, profile), PATH, PROVIDER, KIND):
        return {"recorded": 0, "skipped": "excluded"}
    if not await _edr_present(db, organization_id):
        return {"recorded": 0, "skipped": "no_edr_source"}
    from app.services.ctem_case_rescope import refused_premises

    counts = {"devices": 0, "no_sensor": 0, "sensor_silent": 0, "silent_everywhere": 0, "recorded": 0}
    done: set[str] = set()
    after: uuid.UUID | None = None
    truncated = False
    while True:
        if counts["devices"] >= MAX_RECORDS:
            truncated = True
            break
        size = min(PAGE_SIZE, MAX_RECORDS - counts["devices"])
        page = await _read_devices(db, organization_id, after, size)
        if not page:
            break
        counts["devices"] += len(page)
        found = findings(page, await _sensor_seen(db, organization_id, page), now=at, stale_days=stale_days, done=done)
        # #4803: a silent sensor whose device every other source stopped seeing too is not a coverage gap.
        refused = await refused_premises(
            db,
            organization_id,
            [
                (f"{PATH}:{PROVIDER}:{detail}:{device_key(record)}", evidence, at)
                for record, detail, evidence in found
                if detail == "sensor_silent"
            ],
            now=at,
            stale_days=stale_days,
        )
        pending = ctem_case_loop.PendingEvents()
        for record, detail, evidence in found:
            key = device_key(record)
            if f"{PATH}:{PROVIDER}:{detail}:{key}" in refused:
                counts["silent_everywhere"] += 1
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
        if len(page) < size:
            break
    return {**counts, "truncated": truncated}
