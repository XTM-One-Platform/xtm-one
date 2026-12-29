# SPDX-License-Identifier: Apache-2.0

"""Recording the signals waiting in the inbox."""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

from app.core.utils import format_exception_message
from app.services.ctem.core import cpu_lanes
from app.services.ctem.scoping import gate_reads
from app.services.ctem.signals import signal_inbox as ctem_signal_inbox

logger = logging.getLogger(__name__)


async def record(
    provider: str, integration_id: str, event_key: str, payload: dict[str, Any], *, verified: bool
) -> bool:
    """What the webhook used to do inline: hand one delivery to its recorders. ``True`` when a signal was recorded.

    #2584: the signal is recorded on the intake engine (``database.intake_session``), its own
    connection budget, so draining an OpenCTI catch-up never takes the web pool the UI waits on.
    """
    from app.core.database import intake_session
    from app.services.ctem.cases import openaev_deliveries, source_events
    from app.services.ctem.cases import openaev_events as ctem_openaev_events
    from app.services.ctem.scoping import analyst_mark as ctem_analyst_mark

    lap = time.monotonic()
    if provider == "openaev":
        await ctem_openaev_events.stamp_reachability_assertion(
            event_key, payload, integration_id=str(integration_id), verified=verified
        )
        # #5318: a degraded scenario's inject targets, so its regression resolves on them.
        await ctem_openaev_events.stamp_scenario_targets(
            event_key, payload, integration_id=str(integration_id), verified=verified
        )
        # #3208: a finding's host, IP and assets, so the scope gate resolves it on them.
        await ctem_openaev_events.stamp_finding_facts(
            event_key, payload, integration_id=str(integration_id), verified=verified
        )
        # #3509: a created asset's hostname, MACs and external reference, so the scope gate
        # matches it on an inventory row the same way the assignment delivery path does.
        await ctem_openaev_events.stamp_asset_facts(
            event_key, payload, integration_id=str(integration_id), verified=verified
        )
        lap = ctem_signal_inbox.record_step("openaev facts", lap)
    recorded = await source_events.note_event(
        provider,
        event_key,
        payload,
        verified=verified,
        session_factory=intake_session,
        integration_id=str(integration_id) if integration_id else None,
    )
    lap = time.monotonic()
    if provider == "opencti":
        await ctem_analyst_mark.note_event(provider, payload, verified=verified)
        lap = ctem_signal_inbox.record_step("analyst mark", lap)
        named = payload.get(ctem_signal_inbox.TRACKED_KEY)
        if isinstance(named, list) and named:
            # #2583 point 5: path 11, one signal per tracked organization the report or incident names.
            recorded = bool(
                await source_events.note_tracked_organizations(
                    payload, [str(n) for n in named], verified=verified, session_factory=intake_session
                )
            ) or bool(recorded)
            lap = ctem_signal_inbox.record_step("tracked organizations", lap)
    if provider == "openaev":
        await openaev_deliveries.note_event(
            event_key,
            payload,
            verified=verified,
            # #4301: read for the scenario of a finished simulation.
            integration_id=str(integration_id) if integration_id else None,
        )
        ctem_signal_inbox.record_step("openaev event", lap)
    return bool(recorded)


async def drain(limit: int = ctem_signal_inbox.DRAIN_BATCH, *, deadline: float | None = None) -> dict[str, int]:
    """Record up to *limit* waiting deliveries; the counts recorded, retried, dead-lettered, coalesced, deferred.

    The claim (#4280) takes the fresh lane first: deliveries accepted in the last
    :data:`FRESH_WINDOW_SECONDS`, newest first, up to :data:`FRESH_SHARE` of the batch, so a new
    detection records within one pass while a backlog drains; then the backlog by the fewest
    attempts and the oldest (#4152), on the partial index ``ix_ctem_signal_inbox_claim``. The
    batch is recorded oldest first, so :func:`coalesce` always keeps the latest update of an object.

    Rows are read with ``SKIP LOCKED`` and claimed with a lease (``claimed_until``): another pod
    skips them until it expires, and a pod killed mid-batch spends no attempt (#4280). An attempt
    is counted only when a recording raises or times out. The rows recorded, folded or settled
    ``recorded_noop`` are deleted together in one short transaction per batch (#4671: one delete a
    row was one round trip and one commit a delivery, half of what a pass spent on ctem.one); no
    connection is held while a recorder works. A row past an attempt cap is dead-lettered, never
    deleted. A batch cut by a cancellation deletes what it recorded and gives the rest back.

    *deadline* (a ``time.monotonic()`` value, #2774) sizes the claim to the rows the time left can
    record (#4280) and is read before every row: past it the batch stops and the rows left get their
    lease back (counted ``deferred``).

    #4671: inside a pass of :func:`drain_within`, the seconds the batch spends claiming, folding,
    settling no-ops, recording and deleting are added to the pass's phases (:data:`PASS_PHASES`).
    """
    from app.core.database import async_session

    counts = ctem_signal_inbox._counts()
    phases = cpu_lanes.PASS_PHASES.get()
    if deadline is not None:
        left = deadline - time.monotonic()
        if left < ctem_signal_inbox.RECORD_TIMEOUT_SECONDS:
            # #4172: no time left to record one delivery: claim nothing, so nothing is given back or cancelled.
            return counts
        # #4280: never claim more rows than the time left can record at the measured pace.
        limit = max(1, min(limit, int(left / max(ctem_signal_inbox._record_seconds, 0.001))))
    lap = time.monotonic()
    async with async_session() as db:
        rows = await ctem_signal_inbox.claim(db, limit)
        await db.commit()
    lap = ctem_signal_inbox._lap(phases, "claim", lap)
    if not rows:
        return counts
    batch = [
        (
            row.id,
            row.provider,
            row.integration_id,
            row.event_key,
            row.payload,
            row.verified,
            row.attempts,
            row.created_at,
        )
        for row in sorted(rows, key=lambda row: row.created_at)
    ]
    # #4172: the rows claimed and not yet settled; a cancellation gives every one its lease back.
    unsettled = [row[0] for row in batch]
    # #4671: the rows settled for deletion (recorded, folded, recorded_noop), deleted in one statement.
    settled: list[Any] = []
    try:
        # #4888: the versions of one software signal first (CVE and product family), into one recording.
        batch, folded = ctem_signal_inbox.fold_signals(batch)
        batch, same_object = ctem_signal_inbox.coalesce(batch)
        folded.extend(same_object)
        # #6359: the backlog reads below end by a share of the time left, so the batch always reaches its recordings;
        # under an OpenCTI create burst they ran past the budget and grace, and the cancelled batch settled nothing.
        until = ctem_signal_inbox.fold_until(deadline)
        # #4671: and the backlog's waiting deliveries of the batch's signals, absorbed into this batch's one.
        batch, absorbed = await ctem_signal_inbox.absorb_waiting(batch, until=until)
        counts["absorbed"] = absorbed
        # #4280: and across the backlog: a row whose object has a later update waiting is folded into it.
        superseded = await ctem_signal_inbox._superseded(batch, until=until)
        # #4888: a signal's row whose signal has a later delivery waiting gives it its versions and is folded.
        superseded |= await ctem_signal_inbox._fold_into_later(batch, until=until)
        if superseded:
            folded.extend(superseded)
            batch = [row for row in batch if row[0] not in superseded]
        for row_id in folded:
            settled.append(row_id)
            unsettled.remove(row_id)
        counts["coalesced"] = len(folded)
        lap = ctem_signal_inbox._lap(phases, "fold", lap)
        # #4280: a delivery no recorder can use is settled before the scope gate, with no recording.
        noop = await ctem_signal_inbox._settle_noops(batch)
        if noop:
            settled_noop = set(noop)
            for row_id in noop:
                settled.append(row_id)
                unsettled.remove(row_id)
            batch = [row for row in batch if row[0] not in settled_noop]
            counts["recorded_noop"] = len(noop)
        lap = ctem_signal_inbox._lap(phases, "noop", lap)
        for row in batch:
            # #4172: a recording is started only with RECORD_TIMEOUT_SECONDS left before the deadline, so
            # the pass ends inside its budget instead of running into the grace and its cancellation.
            if deadline is not None and deadline - time.monotonic() < ctem_signal_inbox.RECORD_TIMEOUT_SECONDS:
                counts["deferred"] = len(unsettled)
                await ctem_signal_inbox._give_back(list(unsettled))
                unsettled.clear()
                break
            try:
                recorded = await _record_row(row, counts)
            except Exception:
                # #5235: a write that failed around one row (a DB connect timeout on its retry) fails that row
                # only: it keeps its attempts and gets its lease back with the rest, the batch goes on.
                logger.warning("CTEM signal inbox: delivery %s not settled, left for its lease", row[0], exc_info=True)
                continue
            if recorded:
                settled.append(row[0])
            unsettled.remove(row[0])
        lap = ctem_signal_inbox._lap(phases, "record", lap)
    except asyncio.CancelledError:
        # #4172: a cancelled pass never counts as an attempt: the claimed rows it did not settle, the one
        # being recorded included, get their lease back (shielded, the cancellation is already under way).
        # #4671: the rows it recorded before the cancellation are deleted in the same shielded step.
        if settled or unsettled:
            await asyncio.shield(ctem_signal_inbox._settle_cut_batch(list(settled), list(unsettled)))
        raise
    try:
        await ctem_signal_inbox._delete_many(settled)
        # #5235: the rows whose settling failed (left in ``unsettled`` by the loop) get their lease back.
        if unsettled:
            await ctem_signal_inbox._give_back(list(unsettled))
    except Exception:
        # #5235: never fails the drain's worker group; a recorded row left behind records again past its lease.
        logger.warning("CTEM signal inbox: batch of %d rows not settled", len(settled), exc_info=True)
    ctem_signal_inbox._lap(phases, "settle", lap)
    return counts


async def _record_row(row: tuple[Any, ...], counts: dict[str, int]) -> bool:
    """Record one claimed row within :data:`RECORD_TIMEOUT_SECONDS`; ``True`` once recorded.

    A recorded row is deleted by the caller with the rest of its batch (#4671); a row that raised or
    timed out is kept for a retry or dead-lettered here, never deleted.
    """
    row_id, provider, integration_id, event_key, payload, verified, attempts = row[:7]
    started = time.monotonic()
    try:
        await asyncio.wait_for(
            record(provider, integration_id, event_key, payload or {}, verified=verified),
            timeout=ctem_signal_inbox.RECORD_TIMEOUT_SECONDS,
        )
    except TimeoutError:
        # #4152: a slow recording spends an attempt, so it goes behind the fresh deliveries of the next
        # batch; past MAX_SLOW_ATTEMPTS it is dead-lettered (#4280), never retried forever ahead of the rest.
        ctem_signal_inbox._note_record_time(time.monotonic() - started)
        error = f"recording took over {ctem_signal_inbox.RECORD_TIMEOUT_SECONDS:.0f}s"
        if attempts + 1 >= ctem_signal_inbox.MAX_SLOW_ATTEMPTS:
            logger.error(
                "CTEM signal inbox: delivery %s (%s %s) dead-lettered after %d attempts over %.0fs each",
                row_id,
                provider,
                event_key,
                attempts + 1,
                ctem_signal_inbox.RECORD_TIMEOUT_SECONDS,
            )
            counts["dead_lettered"] += 1
            await ctem_signal_inbox._dead_letter(row_id, error)
            return False
        logger.warning(
            "CTEM signal inbox: delivery %s (%s %s) took over %.0fs to record; left for a retry",
            row_id,
            provider,
            event_key,
            ctem_signal_inbox.RECORD_TIMEOUT_SECONDS,
        )
        counts["retried"] += 1
        await ctem_signal_inbox._retry(row_id, error)
        return False
    except Exception as exc:
        error = format_exception_message(exc)
        if attempts + 1 >= ctem_signal_inbox.MAX_ATTEMPTS:
            logger.error(
                "CTEM signal inbox: delivery %s (%s %s) dead-lettered after %d attempts: %s",
                row_id,
                provider,
                event_key,
                attempts + 1,
                error,
            )
            counts["dead_lettered"] += 1
            await ctem_signal_inbox._dead_letter(row_id, error)
        else:
            counts["retried"] += 1
            await ctem_signal_inbox._retry(row_id, error)
        return False
    ctem_signal_inbox._note_record_time(time.monotonic() - started)
    counts["recorded"] += 1
    return True


async def drain_within(
    budget_seconds: float = ctem_signal_inbox.DRAIN_BUDGET_SECONDS, limit: int = ctem_signal_inbox.DRAIN_BATCH, *, deadline: float | None = None
) -> dict[str, int]:
    """Drain batch after batch until the inbox is empty or the deadline has passed; the summed counts.

    The deadline is *deadline* when given, else now plus *budget_seconds*. It is read before
    every row (#2774), so a slow recorder never holds the pass past it by more than one row.
    #4280: :func:`drain_workers` workers drain side by side, each its own claimed batch, over the
    same kept gate reads; one worker that finds the inbox empty stops, the others go on.
    #4671: a pass that settled or deferred anything logs where its time went (``pass phases``).
    """
    totals = ctem_signal_inbox._counts()
    started = time.monotonic()
    stop = deadline if deadline is not None else started + budget_seconds
    if len(ctem_signal_inbox._SHARED_GATE_READS) > ctem_signal_inbox.SHARED_GATE_READS_MAX:
        ctem_signal_inbox._SHARED_GATE_READS.clear()
    # #4671: where the pass spends its time, logged once per pass that settled or deferred anything.
    phases = ctem_signal_inbox._phases()
    token = cpu_lanes.PASS_PHASES.set(phases)
    try:
        return await _drain_pass(limit, stop, started, totals, phases, (time.process_time(), time.thread_time()))
    finally:
        cpu_lanes.PASS_PHASES.reset(token)


async def _drain_pass(
    limit: int,
    stop: float,
    started: float,
    totals: dict[str, int],
    phases: dict[str, float],
    cpu_started: tuple[float, float],
) -> dict[str, int]:
    """The body of :func:`drain_within`, its phases bound to the context.

    *cpu_started*: the process CPU and the CPU of this (the event loop's) thread when the pass began.
    """
    from app.services.ctem.scoping.scope_gate_store import local_record_time_gate, shared_reads

    # #4152: each delivery records in its own session, so the scope gate rebuilt the organization's
    # software profile and link index for every one (seconds each on a large inventory: every
    # delivery ran past RECORD_TIMEOUT_SECONDS). One pass shares them, as the purge resync does (#3139).
    # #4172: and the passes keep them from one to the next, built ahead of any recording.
    # #4280: and no delivery waits on an OpenCTI read at record time: a signal that needs one is
    # recorded ``new`` and decided by the scope gate's bulk pass (``drain_new``), reads taken up front.
    with shared_reads(ctem_signal_inbox._SHARED_GATE_READS), local_record_time_gate():
        ready = await gate_reads.cached_reads_ready(stop)
        ctem_signal_inbox._lap(phases, "gate", started)
        if not ready:
            return totals
        workers = ctem_signal_inbox.drain_workers()
        if workers == 1:
            await _drain_worker(limit, stop, totals)
        else:
            # #4280: the tasks copy this context, so every worker records under the same kept reads and gate.
            async with asyncio.TaskGroup() as group:
                for _ in range(workers):
                    group.create_task(_drain_worker(limit, stop, totals))
    if any(totals.values()):
        logger.info(
            "CTEM signal inbox: pass phases: %s",
            ctem_signal_inbox.phase_line(
                phases,
                totals,
                workers=workers,
                wall=time.monotonic() - started,
                cpu=time.process_time() - cpu_started[0],
                loop_cpu=time.thread_time() - cpu_started[1],
            ),
        )
    return totals


async def _drain_worker(limit: int, stop: float, totals: dict[str, int]) -> None:
    """One drain worker: batch after batch until the inbox is empty, only retries are left or *stop* passed."""
    while True:
        try:
            counts = await drain(limit, deadline=stop)
        except Exception:
            # #5235: one DB connect timeout (the claim's session) ends this worker alone, never the pass's
            # TaskGroup: the other workers go on, the rows of a failed claim keep their lease and attempts.
            logger.warning("CTEM signal inbox: drain worker stopped on an error", exc_info=True)
            return
        for key, value in counts.items():
            totals[key] = totals.get(key, 0) + value
        handled = sum(
            counts.get(key, 0) for key in ("recorded", "recorded_noop", "dead_lettered", "coalesced", "absorbed")
        )
        # Empty, or only retries left (a batch that recorded nothing): wait for the next pass.
        if handled == 0 or counts.get("deferred") or time.monotonic() >= stop:
            return
