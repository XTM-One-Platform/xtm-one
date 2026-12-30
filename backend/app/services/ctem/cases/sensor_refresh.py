# SPDX-License-Identifier: Apache-2.0

"""The activity of the silent sensors, asked from their source before the inventory evaluation judges them (#7319).

The first step of the coverage part of the daily evaluation (``inventory_staleness._coverage_passes``). It asks, in
batches and with no database connection held, the last activity of:

- the records stored silent;
- the devices of a silent-sensor finding that is open, or was seen within the staleness threshold. This is how the
  date an earlier status wrote as an activity is corrected, and a finding closed on it raised again.

``services/sensor_activity.settled`` then decides each record on the row as it is stored after the read. A device no
inventory record holds gets its activity on the evidence of its control member.
"""

from __future__ import annotations

import logging
import re
import uuid
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import String, cast, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ctem_case import OPEN_STATES, CtemCase, CtemCaseEvent, CtemCaseIssue
from app.models.ctem_signal import CtemSignal
from app.models.organization_asset_record import OrganizationAssetRecord as Rec
from app.services import sensor_activity
from app.services.ctem.cases import device_lifecycle, member_ends, sensor_coverage
from app.services.ctem.core.system_actor import SYSTEM_ACTOR
from app.services.ctem.risks import case_events, case_keys
from app.services.ctem.scoping import coverage_causes
from app.services.ctem.signals import signal_sources
from app.services.ctem.signals.case_link import SIGNAL_SOURCE
from app.services.sensor_activity import ActivityRead, ActivityReading, Finding

logger = logging.getLogger(__name__)

#: Who writes the sensor fields, in the change log of the inventory (a source's own write, never a person's).
ORIGIN = "sync:sensor-activity"
ACTOR = "system:ctem"
#: Values one lookup query binds at most.
_CHUNK = 500
_DEVICE = re.compile(r"^(asset|record):([0-9a-f-]{36})")


@dataclass
class Findings:
    """The silent-sensor findings, by each name their device is known under."""

    by_key: dict[tuple[str, str], Finding] = field(default_factory=dict)
    #: Device id to its open control members, for the devices no inventory record holds.
    members: dict[str, list[uuid.UUID]] = field(default_factory=dict)

    def add(self, kind: str, value: str, finding: Finding) -> None:
        if value:
            self.by_key[(kind, value)] = finding.with_(self.by_key.get((kind, value)))

    def named(self, kind: str) -> list[str]:
        return sorted(value for found, value in self.by_key if found == kind)

    def of(self, record: Any) -> Finding | None:
        """The finding of *record*'s device, ``None`` when it has none."""
        out: Finding | None = None
        for kind, value in (
            ("asset", str(record.asset_id or "")),
            ("record", str(record.id)),
            ("device", str(record.external_id or "").lower()),
            ("name", str(record.name_key or "")),
        ):
            found = self.by_key.get((kind, value))
            if found is not None:
                out = found.with_(out)
        return out


async def findings(db: AsyncSession, organization_id: uuid.UUID, source: str, since: datetime) -> Findings:
    """The silent-sensor findings of *source* that are open, or were seen after *since*."""
    from app.services.inventory.rows import name_key

    rows = await db.execute(
        select(
            CtemSignal.id,
            CtemSignal.trigger_path,
            CtemSignal.source_provider,
            CtemSignal.subject_ref,
            CtemSignal.dedupe_key,
            CtemSignal.evidence,
            CtemSignal.first_seen_at,
            CtemCaseIssue.open,
            CtemCase.state,
        )
        .join(CtemCaseIssue, CtemCaseIssue.external_id == cast(CtemSignal.id, String))
        .join(CtemCase, CtemCase.id == CtemCaseIssue.case_id)
        .where(
            CtemSignal.organization_id == organization_id,
            CtemCaseIssue.source == SIGNAL_SOURCE,
            CtemSignal.subject_kind == "asset",
            or_(
                CtemSignal.dedupe_key.like(f"{member_ends.SENSOR_GAP}sensor_silent:%"),
                CtemSignal.trigger_path == "control_decay",
            ),
            or_(CtemCaseIssue.open.is_(True), CtemSignal.last_seen_at >= since),
        )
    )
    out = Findings()
    for row in rows.all():
        found = Finding(bool(row.open) and row.state in OPEN_STATES, sensor_activity.stamp(row.first_seen_at))
        if row.trigger_path != "control_decay":
            on = _DEVICE.match(str(row.dedupe_key)[len(f"{member_ends.SENSOR_GAP}sensor_silent:") :])
            if on is not None:
                out.add(on[1], on[2], found)
            continue
        evidence = row.evidence if isinstance(row.evidence, dict) else {}
        if source not in (evidence.get("source_read"), row.source_provider) or not coverage_causes.is_silent_sensor(
            row
        ):
            continue
        device = str(evidence.get("device_id") or "").strip().lower()
        if device:
            out.add("device", device, found)
            if found.open:
                out.members.setdefault(device, []).append(row.id)
        else:
            out.add("name", name_key(str(row.subject_ref or "")), found)
    return out


async def _candidates(
    db: AsyncSession, organization_id: uuid.UUID, source: str, found: Findings
) -> dict[uuid.UUID, str]:
    """``{record id: device id}`` of the records of *source* to ask about."""
    base = (Rec.organization_id == organization_id, func.lower(Rec.source) == source)
    out: dict[uuid.UUID, str] = {}

    async def _add(*where: Any) -> None:
        rows = await db.execute(select(Rec.id, Rec.external_id).where(*base, *where))
        out.update({record_id: str(external_id).lower() for record_id, external_id in rows.all()})

    await _add(Rec.fields["sensor_status"].astext == sensor_activity.SILENT)
    columns: dict[str, tuple[Any, Callable[[str], Any]]] = {
        "asset": (Rec.asset_id, uuid.UUID),
        "record": (Rec.id, uuid.UUID),
        "device": (func.lower(Rec.external_id), str),
        "name": (Rec.name_key, str),
    }
    for kind, (column, typed) in columns.items():
        values = [typed(value) for value in found.named(kind)]
        for start in range(0, len(values), _CHUNK):
            await _add(column.in_(values[start : start + _CHUNK]))
    return out


async def _bearers(db: AsyncSession, source: str, reading: ActivityReading) -> list[str | None]:
    """A bearer per connected integration of *source*, ``None`` for one that cannot be read. Ends the transaction."""
    from app.models.integration import Integration
    from app.services import exposure_findings
    from app.services.integration_tools import _get_token

    connected = await signal_sources.platform_connected_ids(db, (source,))
    intake = await exposure_findings.intake_states(db)
    tokens: list[tuple[str, str]] = []
    for integration_id in sorted(connected.get(source) or set()):
        token = ""
        integration = await db.get(Integration, uuid.UUID(integration_id))
        # #4642: an integration whose intake is off is never read.
        if integration is not None and intake.get(str(integration_id).lower(), True):
            owner = str(integration.user_id) if integration.user_id else None
            token = str(await _get_token(db, integration_id, source, user_id=owner, integ=integration) or "").strip()
        tokens.append((integration_id, token))
    await db.commit()
    return [(await reading.exchange(token, iid))[0] if token else None for iid, token in tokens]


async def _write(
    db: AsyncSession,
    organization_id: uuid.UUID,
    batch: Iterable[uuid.UUID],
    read: ActivityRead,
    found: Findings,
    *,
    stale_days: int,
    now: datetime,
) -> int:
    """Settle the records of one batch, read again under the inventory's lock; how many changed. Commits."""
    from app.services.inventory import asset_records

    ids = list(batch)
    if not ids:
        return 0
    await asset_records.lock_organization(db, organization_id)
    records = (
        await db.execute(
            select(Rec)
            .where(Rec.organization_id == organization_id, Rec.id.in_(ids))
            .execution_options(populate_existing=True)
        )
    ).scalars()
    rows: list[dict[str, Any]] = []
    for record in records:
        changes = sensor_activity.settled(
            record.fields or {},
            record.last_seen_at,
            str(record.external_id),
            read,
            found.of(record),
            stale_days=stale_days,
            now=now,
        )
        if changes:
            rows.append({**asset_records.record_row(record), **changes})
    if rows:
        await asset_records.upsert_records(db, organization_id, rows, origin=ORIGIN, actor=ACTOR)
    await db.commit()
    return len(rows)


async def _write_members(db: AsyncSession, found: Findings, devices: Iterable[str], read: ActivityRead) -> None:
    """Keep the activity of the devices no record holds on the evidence of their control members. Commits."""
    dated = {i: read.events[device] for device in devices if device in read.events for i in found.members[device]}
    if dated:
        for signal in (await db.execute(select(CtemSignal).where(CtemSignal.id.in_(dated)))).scalars():
            signal.evidence = {**(signal.evidence or {}), sensor_activity.LAST_EVENT: dated[signal.id].isoformat()}
    await db.commit()


#: The ``from_value`` of the one note a case keeps about an activity its source refuses to give.
REFUSED_NOTE = "sensor activity read"


async def _note_refusal(
    db: AsyncSession, organization_id: uuid.UUID, error: str, *, stale_days: int, now: datetime
) -> None:
    """Say on the open case of the silent sensors that its source refuses the activity (*error* names the permission).

    One note, refreshed in place; with no *error* a note already written says the activity is read again. Commits.
    """
    cases = (
        await db.execute(
            select(CtemCase).where(
                CtemCase.organization_id == organization_id,
                CtemCase.state.in_(OPEN_STATES),
                CtemCase.demo.is_(False),
                CtemCase.remediation_kind.in_(("restore_coverage", "restore_control")),
            )
        )
    ).scalars()
    held = {case.id for case in cases if case_keys.is_silent_sensor_case(case)}
    if not held:
        await db.commit()
        return
    notes = {
        note.case_id: note
        for note in (
            await db.execute(
                select(CtemCaseEvent).where(
                    CtemCaseEvent.case_id.in_(held),
                    CtemCaseEvent.kind == "note",
                    CtemCaseEvent.from_value == REFUSED_NOTE,
                )
            )
        ).scalars()
    }
    state = "refused" if error else "read"
    said = (
        f"The last activity of the sensors is not read: {error}. Until it is, a device leaves this case once its source "
        f"has reported it active for {stale_days} days."
        if error
        else "The last activity of the sensors is read again."
    )[:2000]
    for case_id in sorted(held, key=str):
        note = notes.get(case_id)
        if note is None and error:
            db.add(
                case_events.case_event(
                    case_id, SYSTEM_ACTOR, "note", now, from_value=REFUSED_NOTE, to_value=state, reason=said
                )
            )
        elif note is not None and (note.to_value, note.reason) != (state, said):
            note.to_value, note.reason, note.at = state, said, now
    await db.commit()


async def evaluate(
    db: AsyncSession,
    *,
    organization_id: uuid.UUID,
    stale_days: int,
    now: datetime,
    deadline: float | None = None,
    resume: dict[str, Any] | None = None,
    keep: Callable[[dict[str, Any]], Awaitable[None]] | None = None,
) -> dict[str, Any]:
    """Ask the activity of the silent sensors and settle their records, committed batch by batch; the counts.

    Past *deadline* it stops between two batches and answers ``complete`` False; *keep* is given the position after each,
    *resume* is that position. A failure is logged and answered: every device then keeps its state.
    """
    counts = {"asked": 0, "changed": 0, "unread": 0, **(resume["counts"] if resume else {})}
    done: tuple[str, str] = (resume["source"], resume["after"]) if resume else ("", "")
    try:
        for source in sensor_activity.provable_sources():
            reading = sensor_activity.reading_of(source)
            if reading is None or source < done[0] or source not in sensor_coverage.edr_sources():
                continue
            found = await findings(db, organization_id, source, now - timedelta(days=stale_days))
            records = await _candidates(db, organization_id, source, found)
            by_device: dict[str, list[uuid.UUID]] = {}
            for record_id, device in records.items():
                by_device.setdefault(device, []).append(record_id)
            for device in found.members:
                by_device.setdefault(device, [])
            devices = sorted(d for d in by_device if d and (source, d) > done)
            if not devices:
                continue
            bearers = await _bearers(db, source, reading)
            told: str | None = None
            async for batch, read in sensor_activity.ask_all(reading, bearers, devices):
                counts["asked"] += len(batch)
                if read.error:
                    counts["unread"] += len(batch)
                    logger.warning(
                        "CTEM sensor activity of %s %s device(s) not read: %s", len(batch), source, read.error
                    )
                counts["changed"] += await _write(
                    db,
                    organization_id,
                    (i for d in batch for i in by_device[d]),
                    read,
                    found,
                    stale_days=stale_days,
                    now=now,
                )
                await _write_members(db, found, (d for d in batch if d in found.members and not by_device[d]), read)
                refusal = read.error if read.refused else ""
                if refusal != told and (read.refused or not read.error):
                    await _note_refusal(db, organization_id, refusal, stale_days=stale_days, now=now)
                    told = refusal
                if keep is not None:
                    await keep({"source": source, "after": batch[-1], "counts": counts})
                if batch[-1] != devices[-1] and device_lifecycle.past(deadline):
                    return {**counts, "complete": False}
    except Exception:
        logger.warning(
            "CTEM sensor activity of %s not settled; every device keeps its state", organization_id, exc_info=True
        )
        try:
            await db.rollback()
        except Exception:
            logger.debug("CTEM sensor activity: rollback after the failed step failed too", exc_info=True)
        return {**counts, "failed": True}
    return counts
