# SPDX-License-Identifier: Apache-2.0

"""The sensor coverage pass."""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.services.ctem.cases import case_publish, case_rescope, device_lifecycle, signal_admission, signal_record
from app.services.ctem.cases import sensor_coverage as ctem_sensor_coverage
from app.services.ctem.scoping import pending_events
from app.services.ctem.signals import signal_sources
from app.services.ctem.signals import signals as ctem_signals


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
    at = now or datetime.now(UTC)
    if signal_sources.is_excluded(
        await signal_sources.excluded_for(db, organization_id, profile),
        ctem_sensor_coverage.PATH,
        ctem_sensor_coverage.PROVIDER,
        ctem_sensor_coverage.KIND,
    ):
        return {"recorded": 0, "skipped": "excluded"}
    if not await ctem_sensor_coverage._edr_present(db, organization_id):
        return {"recorded": 0, "skipped": "no_edr_source"}

    counts = {
        "devices": 0,
        "no_sensor": 0,
        "sensor_silent": 0,
        ctem_sensor_coverage.MERGE_CANDIDATE: 0,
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
        done = await ctem_sensor_coverage._judged(db, organization_id, after, at)
    while True:
        if counts["devices"] >= ctem_sensor_coverage.MAX_RECORDS:
            truncated = True
            break
        if device_lifecycle.past(deadline):
            return {**counts, "complete": False}
        size = min(ctem_sensor_coverage.PAGE_SIZE, ctem_sensor_coverage.MAX_RECORDS - counts["devices"])
        page = await ctem_sensor_coverage._read_devices(db, organization_id, after, size)
        if not page:
            break
        counts["devices"] += len(page)
        seen = await ctem_sensor_coverage._sensor_seen(db, organization_id, page)
        matches = await ctem_sensor_coverage.match_sensors(
            db, organization_id, ctem_sensor_coverage._unsensored(page, seen)
        )
        if silenced := ctem_sensor_coverage._silenced(page, seen, at - timedelta(days=stale_days)):
            matches = {**matches, **await ctem_sensor_coverage.replacing_sensors(db, organization_id, silenced)}
        found = ctem_sensor_coverage.findings(page, seen, now=at, stale_days=stale_days, done=done, matches=matches)
        # #6397: a device a person retired or closed not_relevant, unseen since, is not raised again.
        settled = await ctem_sensor_coverage._settled(db, organization_id, found)
        # #4803: a silent sensor whose device every other source stopped seeing too is not a coverage gap;
        # #6397: neither is a no_sensor device every device-reported source stopped seeing past the threshold.
        refused = await case_rescope.refused_premises(
            db,
            organization_id,
            [
                (
                    f"{ctem_sensor_coverage.PATH}:{ctem_sensor_coverage.PROVIDER}:{detail}:{ctem_sensor_coverage.device_key(record)}",
                    evidence,
                    at,
                )
                for record, detail, evidence in found
                if ctem_sensor_coverage.device_key(record) not in settled
            ],
            now=at,
            stale_days=stale_days,
        )
        pending = pending_events.PendingEvents()
        for record, detail, evidence in found:
            key = ctem_sensor_coverage.device_key(record)
            if key in settled:
                counts[settled[key]] += 1
                continue
            if f"{ctem_sensor_coverage.PATH}:{ctem_sensor_coverage.PROVIDER}:{detail}:{key}" in refused:
                counts["no_sensor_offline" if detail == "no_sensor" else "silent_everywhere"] += 1
                continue
            counts[detail] += 1
            signal, created = await signal_record.record_signal(
                db,
                organization_id=organization_id,
                signal=ctem_signals.SignalInput(
                    trigger_path=ctem_sensor_coverage.PATH,
                    source_provider=ctem_sensor_coverage.PROVIDER,
                    subject_kind="asset",
                    subject_ref=str(record.name)[:300],
                    lens="inside",
                    subject_label=f"{record.name}: {ctem_sensor_coverage.reason(detail, evidence, stale_days)}"[:300],
                    observed_at=at,
                    evidence={
                        **evidence,
                        "event": "sensor_coverage_gap",
                        "detail": detail,
                        "record_id": str(record.id),
                        "external_id": str(getattr(record, "external_id", None) or ""),
                        "source": str(record.source),
                        "assets": ctem_sensor_coverage.identity_keys(record),
                        ctem_signals.SOURCE_KEY_EVIDENCE: f"{ctem_sensor_coverage.PROVIDER}:{ctem_sensor_coverage.KIND}",
                    },
                    dedupe_key=f"{ctem_sensor_coverage.PATH}:{ctem_sensor_coverage.PROVIDER}:{detail}:{key}",
                ),
                recorded_via="listener",
                recorded_by=ctem_signals.SYSTEM_ACTOR,
                now=at,
            )
            events = await signal_admission.evaluate_after_record(db, signal, created=created)
            if events:
                pending.items.extend(events.items)
                pending.verticals |= events.verticals
                pending.frames.extend(events.frames)
            counts["recorded"] += 1
        after = page[-1].id
        await db.commit()
        await case_publish.publish_pending(pending)
        if keep is not None:
            await keep({"after": str(after), "counts": counts})
        if len(page) < size:
            break
    return {**counts, "truncated": truncated}
