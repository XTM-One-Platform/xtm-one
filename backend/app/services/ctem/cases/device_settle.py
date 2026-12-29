# SPDX-License-Identifier: Apache-2.0

"""Settling the devices of a case member."""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ctem_case import CtemCase, CtemCaseEvent
from app.models.ctem_signal import CtemSignal
from app.services.ctem.cases import signal_record
from app.services.ctem.core import clock
from app.services.ctem.scoping import fix_resolution
from app.services.ctem.scoping import scope_gate_store as store
from app.services.ctem.scoping.decision_devices import COMPARED, compares_devices, recorded_member
from app.services.ctem.signals import member_devices as ctem_member_devices
from app.services.ctem.signals import signals


async def settle(
    db: AsyncSession, row: CtemSignal, event: CtemCaseEvent, case: CtemCase, *, at: datetime
) -> tuple[str, CtemSignal | None]:
    """Give the member *row* back the devices its case closed with, and read the sighting that changed them again.

    Answers ``new device`` with the signal the gate is to decide, ``unread``, or ``held``. A replay is no sighting:
    the count stays.
    """
    event.to_value = COMPARED
    since = clock.as_utc(case.state_since)
    record = recorded_member(event.evidence)
    if record is None or (since is not None and (clock.as_utc(event.at) or since) < since):
        return "held", None  # Written on an earlier close: the case was reopened since.
    if row.subject_kind not in ctem_member_devices._SUBJECTS or not compares_devices(
        row, fix_resolution.fix_of(row).key
    ):
        return "held", None
    said, seen = dict(row.evidence or {}), row.seen_count
    row.evidence = ctem_member_devices._restored(said, record.devices, row.decision)
    await db.flush()
    own = await db.scalar(
        select(CtemSignal).where(
            CtemSignal.organization_id == row.organization_id,
            CtemSignal.recorded_by == row.recorded_by,
            CtemSignal.dedupe_key == ctem_member_devices.own_key(row),
        )
    )
    newer = dict(own.evidence or {}) if own is not None else {}
    signal, created = await signal_record.record_signal(
        db,
        organization_id=row.organization_id,
        signal=signals.SignalInput(
            trigger_path=row.trigger_path,
            source_provider=row.source_provider,
            subject_kind=row.subject_kind,
            subject_ref=row.subject_ref,
            lens=row.lens,
            source_external_id=row.source_external_id,
            subject_label=row.subject_label,
            observed_at=row.observed_at,
            evidence=said,
            dedupe_key=row.dedupe_key,
        ),
        recorded_via=row.recorded_via,
        recorded_by=row.recorded_by,
        now=at,
        recorded_by_agent_id=row.recorded_by_agent_id,
        recorded_by_run_id=row.recorded_by_run_id,
    )
    if signal.id == row.id:
        row.seen_count = seen
        return ("held" if event.to_value else "unread"), None
    if own is not None and signal.id == own.id:
        # The sighting read again is older than what this signal names: it adds its devices, it replaces none.
        replayed = dict(signal.evidence or {})
        signal.evidence = ctem_member_devices.keep_devices(
            newer, replayed, replayed, frozenset(ctem_member_devices._named(replayed))
        )
    return ("new device", signal) if created or store.re_decided_on_sighting(signal) else ("held", None)
