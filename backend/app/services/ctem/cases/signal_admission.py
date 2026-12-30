# SPDX-License-Identifier: Apache-2.0

"""Running the scope gate on a recorded signal and opening its case."""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ctem_signal import CtemSignal
from app.services.ctem.cases import case_open, sighting_reopen
from app.services.ctem.core.cpu_lanes import EVALUATE_TIMINGS
from app.services.ctem.scoping import opening_pause, pending_events
from app.services.ctem.scoping import scope_gate_store as ctem_scope_gate_store
from app.services.ctem.signals import signal_inbox, signals

logger = logging.getLogger(__name__)


async def evaluate_after_record(db: AsyncSession, row: CtemSignal, *, created: bool) -> Any:
    """The gate on a signal just recorded, then its case (#857); a failure never refuses the signal.

    A gate failure is retried once with local reads only (no OpenCTI or OpenCRQ
    call); a second failure leaves it ``new`` for :func:`recheck_new`, the
    scheduled pass. A case that could not be opened leaves it ``confirmed`` for
    the scheduled sweep. Answers the
    case events to raise once the caller has committed
    (``case_publish.publish_pending``).
    """
    pending = pending_events.PendingEvents()
    # A re-sighting of an unmatched signal is decided again (#1505): the inventory may hold it now.
    # A re-sighting of a watchlist signal too (#2581): a rising EPSS, a new KEV flag or an asset
    # now internet-facing may confirm it and open its case.
    # #4282: an update that changed a field the gate reads (CVSS, EPSS, KEV, CPE, fix) decides it again too,
    # in any state the gate moves, except a signal a person dismissed.
    gate_changed = bool(getattr(row, "gate_fields_changed", False))
    gate_changed = (
        gate_changed and row.state in ctem_scope_gate_store.GATED_STATES and not ctem_scope_gate_store.dismissed(row)
    )
    # #5238: a ``version_not_affected`` discard too: the asset may now report a version below the fix.
    if not created and not ctem_scope_gate_store.re_decided_on_sighting(row) and not gate_changed:
        # Any other re-sighting raises nothing (#1409), but for a device the check that closed its case left out (#7279).
        await sighting_reopen.reopen_on_sighting(db, row, events=pending)
        return pending

    def recorded(verdict: str | None) -> None:
        # ctem_signal.recorded first (#1409), with the gate's first verdict, then the case events.
        # Only a new signal is recorded: a re-sighting decided again (#1505) raises none.
        # An event that cannot be built never refuses the signal.
        if not created:
            return
        try:
            item = (
                signals.SIGNAL_RECORDED,
                signals.signal_event_data(row, verdict=verdict),
                signals.signal_event_id(signals.SIGNAL_RECORDED, row, "first"),
            )
        except Exception:
            logger.warning("ctem_signal.recorded not built for %s", getattr(row, "id", "?"), exc_info=True)
            return
        pending.items.insert(0, item)

    remote = True
    if ctem_scope_gate_store._RECORD_TIME_LOCAL.get() and ctem_scope_gate_store.needs_remote_reads(row):
        if created:
            # #4280: no OpenCTI read on the inbox's record path: drain_new decides it with bulk reads.
            recorded(None)
            return pending
        # #4280: a re-sighting is decided on what is cached; an unread lookup leaves it incomplete (retried), an
        # unread score keeps the verdict that weighed the scores (#6539).
        remote = False
    # #4671: the parts of this step, named apart in the signal inbox's pass log ("gate reads", "gate
    # resolve", "gate decide", ..., "gate case open"): the step was 11 to 34 s a pass on ctem.one
    # (build 2f586d4), the largest of a recording, and one number said nothing of where it went.
    timings: dict[str, float] = {}
    token = EVALUATE_TIMINGS.set(timings)
    try:
        return await _decide_and_open(db, row, remote=remote, pending=pending, timings=timings, recorded=recorded)
    finally:
        EVALUATE_TIMINGS.reset(token)
        signal_inbox.add_record_seconds({f"gate {name}": seconds for name, seconds in timings.items()})


async def _decide_and_open(
    db: AsyncSession,
    row: CtemSignal,
    *,
    remote: bool,
    pending: Any,
    timings: dict[str, float],
    recorded: Callable[[str | None], None],
) -> Any:
    """The gate's decision on *row*, then its case (:func:`evaluate_after_record`); never raises.

    *timings* gets what :func:`evaluate` timed, ``setup`` (its profile, primary-asset index and
    scenario reads, and a held signal's join, the time it did not name) and ``case open``.
    """
    # #6580: the gate itself joins a hunt hit or a held signal to its case. It gets no *pending*: the re-check such a
    # join asks for is raised at the commit (``commit_events``), so a failed attempt drops it with its savepoint and
    # a case step that fails later does not, and a re-sighting raises no ``ctem_signal.triaged``.
    started = time.monotonic()
    # Read now: a savepoint rolled back on a database error expires the row (#6622).
    row_id = getattr(row, "id", "?")
    try:
        async with db.begin_nested():
            await ctem_scope_gate_store.evaluate(db, row, remote_reads=remote)
        named = sum(timings.get(step, 0.0) for step in ctem_scope_gate_store._EVALUATE_STEPS)
        timings["setup"] = round(max(0.0, time.monotonic() - started - named), 3)
    except Exception:
        logger.warning(
            "CTEM scope gate failed on signal %s; deciding it again without remote reads",
            row_id,
            exc_info=True,
        )
        await ctem_scope_gate_store._reread_expired(db, row)
        try:
            async with db.begin_nested():
                await ctem_scope_gate_store.evaluate(db, row, remote_reads=False)
        except Exception:
            logger.warning(
                "CTEM scope gate not run on signal %s; it stays new for the scheduled recheck",
                row_id,
                exc_info=True,
            )
            await ctem_scope_gate_store._reread_expired(db, row)
            recorded(None)
            return pending
    verdict = signals.verdict_of(row.state)
    try:
        # #1951: nothing opens while an administrator paused case opening; the signal waits confirmed.
        opening = time.monotonic()
        if await opening_pause.is_on(db, "cyber"):
            async with db.begin_nested():
                await case_open.open_from_signal(db, row, events=pending)
        timings["case open"] = round(timings.get("case open", 0.0) + time.monotonic() - opening, 3)
    except Exception:
        # Only the failed step wrote there: what the gate's join asked for is not in it.
        pending.items.clear()
        logger.warning("CTEM case not opened for signal %s; the sweep retries", row_id, exc_info=True)
        await ctem_scope_gate_store._reread_expired(db, row)
    recorded(verdict)
    return pending
