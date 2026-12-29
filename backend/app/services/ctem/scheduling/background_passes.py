# SPDX-License-Identifier: Apache-2.0

"""The CTEM passes, run off the scheduler tick (#2774).

Until #2774 the scheduler tick ran every CTEM pass (case expiry, the recheck of
signals left ``new``, the signal inbox, the paced opening, the case sweep, the
case recompute, attack surface, evidence health, inventory evaluation, the
ticketing sync) between the work-item releases and the work-item inbox. A
signal backlog made one of them take minutes, the tick overran its window and
schedules missed their slots.

They run here instead, in their own background task (:func:`run_loop`, started
by ``main.py``), on their own cadence (:data:`LOOP_SECONDS`) and under their own
Redis lock (:data:`LOCK_KEY`), so one replica runs them at a time and no CTEM
backlog ever delays schedule evaluation. Each pass keeps the cadence slot it
had (``recheck_new_due``, ``paced_pass_due``, ``sweep_due``, ``sync_due``, the
profile cadences) and its intake-paused rule (#2528), opens its own session and
is given a deadline (:data:`~app.services.ctem.scheduling.pass_budget.PASS_BUDGET_SECONDS`): the batch passes stop at it
row by row and commit what they did; a pass still running past the deadline and
:data:`~app.services.ctem.scheduling.pass_budget.PASS_GRACE_SECONDS` is cancelled (its open transaction rolls back) and the
next pass runs. What it did not reach waits for its next due run: the next cycle
for a pass without a slot, the next cadence window for one that keeps a slot,
except the case sweep, which gives its slot back when it does not complete
(#4049) so the next cycle runs it again. A cancellation is counted per pass over
a rolling hour (:func:`cancelled_passes`, #4076) and answered by
``get_fleet_health`` as the ``ctem_pass_cancelled`` finding.

dev-docs/ctem-cases.md section 9bis.3 is the contract.
"""

from __future__ import annotations

import asyncio
import contextvars
import logging
import time
import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any

from app.core.utils import format_exception_message
from app.services.ctem.scheduling import pass_budget as ctem_pass_budget
from app.services.ctem.scheduling import pass_runs as ctem_pass_runs

logger = logging.getLogger(__name__)

#: Seconds between two cycles of the CTEM passes on one process.
LOOP_SECONDS = 60.0
#: #4524 slice 3: on a new-signal backlog the loop sleeps what is left of :data:`LOOP_SECONDS` after a cycle,
#: never less than this: a 60 s drain made the cycle ~90 s, and a whole :data:`LOOP_SECONDS` of sleep after it
#: put the passes ~150 s apart (~2,400 decided an hour against a 4,500 target).
BACKLOG_LOOP_MIN_SECONDS = 5.0
#: #4293 reopen: past its budget, when the lookup retry stops itself (inside the grace), keeping what it committed.
#: #4349: the new-signal recheck stops itself at the same point.
LOOKUP_RETRY_STOP_SECONDS = ctem_pass_budget.PASS_GRACE_SECONDS / 2
#: The Redis lock that keeps the passes to one replica at a time.
LOCK_KEY = "ctem:background-passes:lock"
#: #4524 slice 6: the lock's lifetime without a refresh. A replica stopped mid-cycle (a rollout) never runs its
#: release, so the next replica waits this long before its first cycle: 900 s held the passes for 15 minutes at
#: every deploy while the signal inbox grew. A live holder keeps it with :func:`_keep_lock` (every
#: :data:`LOCK_REFRESH_SECONDS`), so a cycle of any length never loses it.
LOCK_SECONDS = 120
#: How often the cycle holding the lock extends it to :data:`LOCK_SECONDS`, well inside it.
LOCK_REFRESH_SECONDS = 30.0
#: A cycle longer than this is logged once, naming its slowest pass.
CYCLE_WARNING_SECONDS = 120.0
#: #4049: the passes that give their cadence slot back when they do not complete (the next cycle runs them again).
#: #4056: the evidence health pass too, resumed from its cursor.
SLOT_RELEASING_PASSES = frozenset({"case sweep", "evidence health"})
#: #4076: the per-pass cancellations of the rolling hour, a sorted set (score: the cancellation's epoch seconds).
#: A new prefix: the #4049 hashes under ``ctem:pass-cancelled:`` are never read and expire within the hour.
CANCELLED_KEY_PREFIX = "ctem:pass-cancelled-at:"
#: The rolling window a cancellation is counted in, and the record's expiry after its last cancellation.
CANCELLED_WINDOW_SECONDS = 3600


def _now() -> float:
    """The wall clock the cancellation window reads (a seam for the tests' fake clock)."""
    return time.time()


_UNLOCK_SCRIPT = "if redis.call('get', KEYS[1]) == ARGV[1] then return redis.call('del', KEYS[1]) else return 0 end"
#: Extends the lock only while this cycle's token still holds it, never a lock another replica took.
_EXTEND_SCRIPT = (
    "if redis.call('get', KEYS[1]) == ARGV[1] then return redis.call('expire', KEYS[1], ARGV[2]) else return 0 end"
)

Pass = Callable[[float], Awaitable[Any]]


async def _paused() -> bool:
    """#2528: a purge job runs; #2820: for the whole job, its resync included, though intake reopens after the delete."""
    from app.services.ctem.cases.intake_pause import job_running

    return bool(await job_running())


async def _case_expiry(_deadline: float) -> None:
    """#11545: an accepted risk past its expiry returns to needs attention."""
    from app.core.database import async_session
    from app.services.ctem.cases.case_publish import publish_pending
    from app.services.ctem.cases.cases_store import expire_acceptances
    from app.services.ctem.risks import accepted_risk_fill as ctem_accepted_risk_fill
    from app.services.ctem.risks import accepted_risk_notice as ctem_accepted_risk_notice
    from app.services.ctem.risks import accepted_risks as ctem_accepted_risks
    from app.services.ctem.scoping import acceptance_fill
    from app.services.ctem.scoping.pending_events import PendingEvents

    events = PendingEvents()
    async with async_session() as db:
        expired = await expire_acceptances(db, events=events)
        # #6744: the ledger follows, then takes the acceptances it does not hold yet, a few a cycle.
        settled = await ctem_accepted_risks.settle(db, now=datetime.now(UTC))
        moved = await ctem_accepted_risk_fill.fill_policy(db)
        filled = await acceptance_fill.fill_cases(db)
        repaired = await acceptance_fill.repair_entries(db)
        await ctem_accepted_risk_fill.correct_reason_sources(db)
        await ctem_accepted_risks.complete_facts(db)
        await ctem_accepted_risk_notice.tell_if_due(db, now=datetime.now(UTC))
        # Always: an entry the repair read and left as it says keeps a mark, so it is not read again.
        await db.commit()
        if expired:
            await publish_pending(events)
            logger.info("Returned or resolved %d CTEM case(s) whose accepted risk expired", expired)
        if settled or moved or filled:
            logger.info("CTEM accepted risks: %d closed, %d moved from the policy, cases %s", settled, moved, filled)
        if repaired:
            logger.info("CTEM #6885: %d accepted risk(s) repaired", repaired)


async def _decide_within(
    name: str,
    deadline: float,
    progress: Any,
    call: Callable[[Any], Awaitable[dict[str, int]]],
) -> dict[str, Any]:
    """#4349: a decide pass (the new-signal recheck, the lookup retry) run under its own stop, on kept gate reads.

    The organization's software profile, link index and OpenCRQ reads come from the signal inbox's
    kept copy (:func:`app.services.ctem.scoping.gate_reads.gate_reads_ready`): rebuilt in a background task
    that outlives the pass, never inside the pass's budget, so the decision step keeps its time. While
    no usable copy exists the pass selects nothing and ends ``partial`` (``gate_reads_pending``).
    The work stops itself :data:`LOOKUP_RETRY_STOP_SECONDS` past the budget, inside the grace: what
    was committed is kept and counted, the rest ``deferred``, never a cancellation (#4293 reopen).
    The outcome carries the seconds each step of the decision took (``phases``).
    """
    from app.core.database import async_session
    from app.services.ctem.scoping import gate_reads
    from app.services.ctem.scoping.scope_gate_store import DECIDE_RESERVE_SECONDS, shared_reads
    from app.services.ctem.signals import signal_inbox as ctem_signal_inbox

    started = time.monotonic()
    with shared_reads(ctem_signal_inbox.shared_gate_reads()):
        ready = await gate_reads.gate_reads_ready(deadline - DECIDE_RESERVE_SECONDS)
        progress.phases["gate_reads"] = round(time.monotonic() - started, 3)
        if not ready:
            logger.info("CTEM %s waits for the gate reads still building", name)
            return {"gate_reads_pending": 1, "stopped": 1, "phases": dict(progress.phases)}
        opening = time.monotonic()
        async with async_session() as db:
            # #6010: the session set-up is a phase of its own, so no part of a run is left outside the phases.
            progress.phases["session"] = round(time.monotonic() - opening, 3)
            left = max(0.0, deadline + LOOKUP_RETRY_STOP_SECONDS - time.monotonic())
            try:
                done: dict[str, Any] = dict(await asyncio.wait_for(call(db), timeout=left))
                await db.commit()
            except TimeoutError:
                # The batch under way rolls back with the session; the batches committed stay.
                await release_session(db, name)
                stopped = progress.outcome()
                logger.warning("CTEM %s stopped at its limit: %s", name, stopped)
                return {**stopped, "stopped": 1, "phases": dict(progress.phases)}
            except asyncio.CancelledError:
                # #4687: cancelled past its budget or at a shutdown: the open transaction is rolled back (or
                # its connection discarded) before the session closes, never left for the next run.
                await release_session(db, name)
                raise
            except Exception as exc:
                await release_session(db, name)
                if not session_unusable(exc):
                    raise
                # #4687: the connection was lost or invalidated mid-pass: the batches committed stay, the
                # rest waits for the next run, which starts on a clean session.
                stopped = progress.outcome()
                logger.warning(
                    "CTEM %s stopped on a lost database connection (%s): %s", name, type(exc).__name__, stopped
                )
                return {**stopped, "stopped": 1, "connection_lost": 1, "phases": dict(progress.phases)}
    if progress.phases:
        done["phases"] = dict(progress.phases)
    return done


#: #4687: how long the rollback of a pass's session may take before its connection is discarded instead.
RELEASE_SECONDS = 5.0


async def release_session(db: Any, name: str) -> None:
    """#4687: roll back *db*'s open transaction so the session never leaves the pass dirty.

    Shielded from the cancellation that may have brought the pass here, and bounded by
    :data:`RELEASE_SECONDS`: a rollback that fails or does not answer (the connection is lost or the
    event loop stalled) invalidates the session's connection, so the pool never hands it out again
    and the next run of the pass starts on a fresh one instead of failing with ``PendingRollbackError``.
    """

    async def _release() -> None:
        try:
            await asyncio.wait_for(db.rollback(), timeout=RELEASE_SECONDS)
        except Exception:
            logger.warning("CTEM %s: session not rolled back, its connection is discarded", name, exc_info=True)
            try:
                await db.invalidate()
            except Exception:
                logger.debug("CTEM %s: session connection not invalidated", name, exc_info=True)

    task = asyncio.ensure_future(_release())
    try:
        await asyncio.shield(task)
    except asyncio.CancelledError:
        # Cancelled again while releasing: the release finishes on its own before the cancellation goes on.
        await asyncio.wait([task])
        raise


def session_unusable(exc: BaseException) -> bool:
    """#4687: whether *exc* left the pass's session unusable (``ctem_scope_gate_store.session_unusable``)."""
    from app.services.ctem.scoping.scope_gate_store import session_unusable as unusable

    return unusable(exc)


async def _new_signal_recheck(deadline: float) -> None:
    """#2530: the signals left ``new`` past the grace, decided; #4349: under its own stop, on kept reads."""
    from app.services.ctem.scoping import scope_gate_store as ctem_scope_gate_store

    if not await ctem_scope_gate_store.recheck_new_due():
        return

    async def _work() -> dict[str, Any]:
        progress = ctem_scope_gate_store.LookupRetryProgress()

        async def _drain(db: Any) -> dict[str, int]:
            return await ctem_scope_gate_store.drain_new(db, deadline=deadline, progress=progress)

        try:
            return await _decide_within("new-signal recheck", deadline, progress, _drain)
        finally:
            _settle_new_signal_regime(progress)

    # #3059: its last run (start, end, settings, counts with deferred) is read by get_ctem_pass_outcomes.
    # #6221: the settings say which regime the pass starts on and why (``regime``, ``regime_reason``).
    undecided = await ctem_pass_runs.track("new_signal_recheck", ctem_pass_runs.new_signal_recheck_settings(), _work())
    if undecided:
        logger.info("CTEM signals left new decided by the scheduled recheck: %s", undecided)


def _settle_new_signal_regime(progress: Any) -> None:
    """#6221: the settings the next new-signal recheck runs on, from what this pass counted and decided.

    Logged once per pass with the settings this pass ran on, so the regime reads in the logs. A pass that
    counted nothing (a failed count, the gate reads still building) leaves the regime as it was.
    """
    from app.services.ctem.scoping import scope_gate_store as store

    counted = progress.backlog
    if counted is None:
        return
    ran, ran_why = store.new_backlog_regime()
    # #6237: a row left ``new`` (its read did not answer) or ``failed`` is not decided; it is still left.
    decided = sum(count for state, count in progress.committed.items() if state not in ("deferred", "failed", "new"))
    regime, why = store.settle_backlog_regime(counted, decided)
    logger.info(
        "CTEM new-signal recheck ran on the %s settings (%s): %d rows past the grace, %d decided; next pass: %s (%s)",
        ran,
        ran_why,
        counted,
        decided,
        regime,
        why,
    )


async def _lookup_retry(deadline: float) -> None:
    """#2542, #2829: the failed software and fix reads, decided again; #3044: on a pass of its own.

    It ran after :func:`_new_signal_recheck` under the same deadline, which the drain of ``new``
    signals spent, so every retried row was deferred and the same oldest rows came back forever.
    """
    from app.services.ctem.scoping import scope_gate_store as ctem_scope_gate_store

    if await _paused():
        return
    # #4524 slice 5: on a ``new`` backlog, once per slot: its cycle time goes to the drain.
    if not await ctem_scope_gate_store.lookup_retry_due():
        return

    async def _work() -> dict[str, Any]:
        progress = ctem_scope_gate_store.LookupRetryProgress()

        async def _retry(db: Any) -> dict[str, int]:
            return await ctem_scope_gate_store.recheck_lookup_failed(db, deadline=deadline, progress=progress)

        # #4293 reopen, #4349: stopped inside the grace, on the kept gate reads (:func:`_decide_within`).
        return await _decide_within("lookup retry", deadline, progress, _retry)

    # #3059: its last run (start, end, settings, counts with deferred) is read by get_ctem_pass_outcomes.
    retried = await ctem_pass_runs.track("lookup_retry", ctem_pass_runs.lookup_retry_settings(), _work())
    if retried:
        logger.info("CTEM signals decided again after a failed software read: %s", retried)


#: #4671 slice 4b: seconds the worker's own drain loop (:func:`run_signal_inbox_loop`) sleeps after a pass that
#: recorded nothing (the inbox empty, only retries left, or the gate reads still building).
DRAIN_LOOP_IDLE_SECONDS = 10.0
#: #4671 slice 4b: seconds it sleeps after a pass that recorded deliveries: the next batch starts at once,
#: the loop still yields to the passes and the HTTP-free work beside it.
DRAIN_LOOP_BUSY_SECONDS = 1.0
#: #4671 slice 4b: whether this process runs the signal inbox on its own loop; the cycle's pass then stands aside.
_drain_loop_running = False
#: #6288 slice 2: whether this process leaves the signal inbox to sibling processes that drain it on their own loop.
_inbox_elsewhere = False
#: #6288 slice 2: whether this process's drains keep the ``signal_inbox`` pass-run record. Exactly one inbox process
#: keeps it: ``ctem_pass_runs.track`` holds one record, one alive key and one history per pass name, so two drains
#: tracked side by side would mark each other ``interrupted`` and overwrite each other's counts.
_tracks_signal_inbox = True


def drain_signal_inbox_untracked() -> None:
    """#6288 slice 2: this process drains the signal inbox beside a sibling that keeps its pass-run record
    (``background_process.plan``): its drains run untracked, their counts still on the inbox metrics."""
    global _tracks_signal_inbox
    _tracks_signal_inbox = False


def leave_signal_inbox_to_its_own_process() -> None:
    """#6288 slice 2: this process runs the passes while sibling processes drain the signal inbox on their own
    loop (``background_process``): the cycle's ``signal inbox`` pass stands aside here for the life of the process."""
    global _inbox_elsewhere
    _inbox_elsewhere = True


async def _signal_inbox(deadline: float) -> None:
    """#2570, #2584: the verified deliveries the webhook accepted, recorded.

    #4671 slice 4b: skipped while this process runs the inbox on its own loop (:func:`run_signal_inbox_loop`,
    the worker); a web process that runs the passes without a worker still drains it here.
    """
    if _drain_loop_running or _inbox_elsewhere:
        return
    await _drain_inbox(deadline)


async def _drain_inbox(deadline: float) -> dict[str, int]:
    """One drain of the signal inbox up to *deadline*, tracked as the ``signal_inbox`` pass; its counts."""
    from app.services.ctem.cases import inbox_drain
    from app.services.ctem.signals import signal_inbox as ctem_signal_inbox

    # #4172: its last run (counts recorded, retried, dropped, coalesced, deferred) is read by get_ctem_pass_outcomes.
    # #6288 slice 2: kept by one inbox process only (:func:`drain_signal_inbox_untracked`).
    work = inbox_drain.drain_within(deadline=deadline)
    if _tracks_signal_inbox:
        drained = await ctem_pass_runs.track("signal_inbox", ctem_pass_runs.signal_inbox_settings(), work)
    else:
        drained = await work
    if any(drained.values()):
        logger.info("CTEM signal inbox drained: %s", drained)
    # #4281: the pass's counts on the settled counter, the oldest-age gauge (0 once drained), and one
    # warning per source past its baseline.
    from app.services.ctem.reporting import signal_inbox_metrics as ctem_signal_inbox_metrics

    ctem_signal_inbox_metrics.note_settled(drained)
    await ctem_signal_inbox_metrics.refresh_oldest_age()
    await ctem_signal_inbox_metrics.check_baseline()
    # #4280: the dead-letter gauge follows the table, not only an administrator's read.
    await ctem_signal_inbox.refresh_dead_letter_gauge(dead_lettered=int(drained.get("dead_lettered", 0) or 0))
    return dict(drained or {})


def signal_inbox_loop_sleep(drained: dict[str, Any]) -> float:
    """#4671 slice 4b: what the drain loop sleeps after a pass that answered *drained*.

    :data:`DRAIN_LOOP_BUSY_SECONDS` when the pass settled deliveries (recorded, settled as no-op, folded or
    dead-lettered), so a backlog drains pass after pass; otherwise :data:`DRAIN_LOOP_IDLE_SECONDS`.
    Deliveries ``deferred`` by a pass that settled some are backlog the pass budget left, never idleness:
    on ctem.one (build 794c71c, 10 Dec 2026) every pass under a 99k backlog deferred by
    ``pass_budget_reached`` and the loop slept the idle 10 s after each one.
    """
    settled = sum(int(drained.get(key, 0) or 0) for key in ("recorded", "recorded_noop", "coalesced", "dead_lettered"))
    if settled:
        return DRAIN_LOOP_BUSY_SECONDS
    return DRAIN_LOOP_IDLE_SECONDS


async def run_signal_inbox_loop() -> None:
    """#4671 slice 4b: the signal inbox drained on a loop of its own, in the worker.

    In the cycle the inbox drained :data:`~app.services.ctem.scheduling.pass_budget.PASS_BUDGET_SECONDS` once per cycle, behind twenty other passes:
    on ctem.one (10 Dec 2026) one pass every ~80 s recorded 35 to 144 deliveries while 95,792 waited. Here it
    drains pass after pass under the same budget, grace and tracking (:func:`run_pass`), sleeping
    :func:`signal_inbox_loop_sleep` between two, on its own database engine (``intake_session``) and its own
    claim (``SKIP LOCKED``, so two workers drain side by side). The cycle's ``signal inbox`` pass stands
    aside while it runs. Cancelled at the worker's stop.
    """
    global _drain_loop_running
    _drain_loop_running = True
    logger.info("CTEM signal inbox: drained on its own loop in this process")
    try:
        while True:
            drained: dict[str, Any] = {}

            async def _drain(deadline: float, into: dict[str, Any] = drained) -> None:
                into.update(await _drain_inbox(deadline))

            await run_pass("signal inbox", _drain)
            await asyncio.sleep(signal_inbox_loop_sleep(drained))
    finally:
        _drain_loop_running = False


async def _paced_opening(_deadline: float) -> None:
    """#2570: the paced opening pass, within the per-minute opening budget."""
    from app.services.ctem.cases import case_opening as ctem_case_opening

    if await _paused() or not await ctem_case_opening.paced_pass_due():
        return
    paced = await ctem_case_opening.paced_pass("cyber")
    if paced and (paced.get("opened") or paced.get("joined")):
        logger.info("CTEM paced case opening: %s", paced)


async def _drop_catch_up(_deadline: float) -> None:
    """#4021: the owners whose ``ctem_case.opened`` was dropped at the queue limit, asked again within minutes."""
    from app.services.ctem.cases import case_drop_catch_up as ctem_case_drop_catch_up

    if await _paused():
        return
    await ctem_case_drop_catch_up.run_due()


async def _atomic_test_watch(deadline: float) -> None:
    """#4879: the atomic tests a case waits on, read by the platform; a finished one moves its case."""
    from app.services.ctem.validation import atomic_test_watch as ctem_atomic_test_watch

    if await _paused():
        return
    counts = await ctem_atomic_test_watch.check(deadline)
    if counts.get("finished"):
        logger.info("CTEM atomic test watch: %s", counts)


async def _retest_watch(deadline: float) -> None:
    """#6849: the re-tests a case waits on outside the native platform; a finished one moves its case."""
    from app.services.ctem.validation import retest

    if await _paused():
        return
    counts = await retest.watch(deadline)
    if counts.get("finished"):
        logger.info("CTEM re-test watch: %s", counts)


async def _coverage_watchdog(deadline: float) -> None:
    """#4964: a coverage with no scenario is reported once; a launch card filed before the scenario is withdrawn."""
    from app.services.ctem.validation import coverage_watchdog as ctem_coverage_watchdog

    if await _paused():
        return
    counts = await ctem_coverage_watchdog.check(deadline)
    if counts.get("reported") or counts.get("withdrawn"):
        logger.info("CTEM coverage watchdog: %s", counts)


async def _detection_desk_gaps(_deadline: float) -> None:
    """#5107: the detection desk's open gaps reconciled between upgrades, once per window on one replica."""
    from app.services import detection_desk_gap_reconcile

    if await _paused():
        return
    counts = await detection_desk_gap_reconcile.run_reconcile_pass()
    # #5107 reopen: a change always, a pass that changed nothing once per hour, so a silent pass shows.
    if detection_desk_gap_reconcile.should_log_pass(counts):
        logger.info("CTEM detection desk gap reconcile: %s", counts)


async def _pir_desk_case_fold(_deadline: float) -> None:
    """#5122: the PIR desk cards linked to their CTEM case between upgrades, once per window on one replica."""
    from app.services import pir_desk_case_fold

    if await _paused():
        return
    await pir_desk_case_fold.run_periodic_pass()


async def _case_sweep(deadline: float) -> None:
    """#857: open the waiting cases, escalate SLA breaches; #1390, #2451 after.

    #4084: the catch-up stops at the deadline, and the sweep always runs at least one step (``min_steps=1``),
    so its cursor moves on every call. #6628: the parked-signal recheck is a pass of its own
    (:func:`_parked_recheck`), so the whole budget is the steps'.
    """
    from app.core.database import async_session
    from app.services.ctem.cases import case_publish
    from app.services.ctem.cases import cases_store as ctem_cases_store
    from app.services.ctem.cases.case_routing import catch_up
    from app.services.ctem.decisions import decision_groups as ctem_decision_groups
    from app.services.ctem.scheduling import case_sweep
    from app.services.ctem.scoping import pending_events
    from app.services.ctem.validation import retest_launches as ctem_retest_launches

    # #2528: no case sweep while a purge of every signal runs.
    if await _paused() or not await case_sweep.sweep_due():
        return

    # #6628: where the sweep is, kept in its run record when it is cancelled.
    progress: dict[str, Any] = {"step": "catch-up", "steps_done": 0}

    async def _work() -> dict[str, Any]:
        # #4049: the catch-up first, in its own session: a sweep that spends the budget
        # on a large backlog never leaves the cases the queue room left behind unasked for a cadence.
        caught_up = await catch_up(deadline=deadline)
        async with async_session() as db:
            pending = pending_events.PendingEvents()
            # #4063: each step of the sweep commits as it ends and the sweep stops at the deadline,
            # its next step kept in a cursor the next sweep resumes from.
            # #4084: at least one step per call, whatever the steps before it spent.
            counts = await case_sweep.sweep(db, events=pending, deadline=deadline, min_steps=1, progress=progress)
            await db.commit()
            progress["step"] = "after the steps"
            await case_publish.publish_pending(pending)
            counts["caught_up"] = caught_up
            stopped = "stopped_at_step" in counts
            if not stopped and time.monotonic() < deadline:
                # #3560: the work a close before #3337/#3563 left open on a closed case ends, once.
                counts["orphans_closed"] = await ctem_cases_store.cancel_orphaned_close_work(db)
                await db.commit()
                # #3589: the evidence requests a close after #3337 left open with no item to select the case.
                counts["evidence_requests_closed"] = await ctem_cases_store.answer_orphaned_evidence_requests(db)
                await db.commit()
            if not stopped and time.monotonic() < deadline:
                counts["decisions_grouped"] = await ctem_decision_groups.consolidate(db)
                await db.commit()
                # #2816: group cards left with deleted cases by an earlier delete heal here.
                counts["groups_pruned"] = await ctem_decision_groups.prune_open_groups(db)
                await db.commit()
                # #4386: duplicate re-test launch approvals of one scenario and asset fold into the oldest.
                counts["launches_folded"] = await ctem_retest_launches.fold_open_launches(db)
                await db.commit()
            # #4084: every sweep is logged, a stopped one (its ``stopped_at_step`` may be 0, falsy) and a
            # complete one with nothing to do (``steps_done`` names how many steps ran), so a quiet log
            # never hides a sweep that does not run.
            logger.info("CTEM case sweep: %s", counts)
        # #4703: a sweep stopped at its deadline is kept ``partial`` (``stopped``), a complete one ``completed``.
        return {**counts, "stopped": True} if stopped else dict(counts)

    try:
        # #4703: its run (start, duration, settings with the budget, counts) is read by get_ctem_pass_outcomes;
        # a cancellation past the budget is kept ``interrupted`` with the budget's reason.
        # #6628: with the step it was in and the steps done.
        outcome = await ctem_pass_runs.track(
            "case_sweep", ctem_pass_runs.case_sweep_settings(), _work(), progress=progress
        )
        if outcome.get("stopped"):
            # #4063: a sweep stopped at its deadline kept what it did; the next cycle resumes it
            # from its cursor instead of waiting a cadence.
            await case_sweep.release_sweep_slot()
    except BaseException:
        # #4049: only a completed sweep spends the slot; a cancelled or failed one gives it back,
        # so the next cycle (LOOP_SECONDS later) runs it again instead of one cadence later.
        await case_sweep.release_sweep_slot()
        raise


async def _score_recheck(deadline: float) -> None:
    """#6320: the signals held ``score_missing`` whose hold is a day old, their scores read again.

    A pass of its own: inside the case sweep it had half of the sweep's budget and no kept gate reads, so it
    decided 0 or 1 row a run, and the seconds it took got the sweep itself cancelled past its budget.
    """
    from app.services.ctem.scoping import scope_gate_store as ctem_scope_gate_store

    if await _paused() or not ctem_scope_gate_store.score_recheck_due():
        return

    async def _work() -> dict[str, Any]:
        progress = ctem_scope_gate_store.LookupRetryProgress()

        async def _recheck(db: Any) -> dict[str, int]:
            return await ctem_scope_gate_store.recheck_score_missing_due(db, deadline=deadline, progress=progress)

        return await _decide_within("score recheck", deadline, progress, _recheck)

    rescored = await ctem_pass_runs.track("score_recheck", ctem_pass_runs.score_recheck_settings(), _work())
    if rescored:
        logger.info("CTEM score_missing signals read again: %s", rescored)


async def _parked_recheck(deadline: float) -> None:
    """#6628: the parked signals decided before the last profile save, decided again (#1505).

    A pass of its own: inside the case sweep it had half of the sweep's budget and no kept gate reads, so it
    decided 0 or 1 row a run, and the seconds it took were the sweep's steps'.
    """
    from app.services.ctem.scoping import parked_recheck
    from app.services.ctem.scoping import scope_gate_store as ctem_scope_gate_store

    if not ctem_scope_gate_store.parked_recheck_due() or await _paused():
        return

    async def _work() -> dict[str, Any]:
        progress = ctem_scope_gate_store.LookupRetryProgress()

        async def _recheck(db: Any) -> dict[str, int]:
            # #4282: every parked signal, whatever its age (no retention window bounds it any more).
            return await parked_recheck.recheck_parked(
                db, seen_within_days=0, deadline=deadline, progress=progress
            )

        return await _decide_within("parked recheck", deadline, progress, _recheck)

    rechecked = await ctem_pass_runs.track("parked_recheck", ctem_pass_runs.parked_recheck_settings(), _work())
    if rechecked:
        logger.info("CTEM unmatched signals re-checked after a profile change: %s", rechecked)


async def _settled_recheck(deadline: float) -> None:
    """#6685, #6703: the signals held on a closed or accepted case before the devices were compared, read once."""
    from app.services.ctem.cases import settled_recheck as ctem_settled_recheck
    from app.services.ctem.scoping import scope_gate_store as ctem_scope_gate_store

    if not ctem_settled_recheck.settled_recheck_due() or await _paused():
        return

    async def _work() -> dict[str, Any]:
        progress = ctem_scope_gate_store.LookupRetryProgress()

        async def _recheck(db: Any) -> dict[str, int]:
            return await ctem_settled_recheck.recheck_settled_holds(db, deadline=deadline, progress=progress)

        return await _decide_within("settled recheck", deadline, progress, _recheck)

    rechecked = await ctem_pass_runs.track("settled_recheck", ctem_pass_runs.settled_recheck_settings(), _work())
    if rechecked:
        logger.info("CTEM settled holds read again: %s", rechecked)


#: #4063: the detached scheduled recompute; one at a time per process.
_REFRESH_TASKS: set[asyncio.Task[None]] = set()
#: #4063: the budget of the detached recompute: it stops before the next identity past it, its rest resumed next cycle.
REFRESH_BUDGET_SECONDS = 240.0


async def _run_cases_refresh(deadline: float) -> None:
    from app.core.database import async_session
    from app.services.ctem.cases import cases_refresh as ctem_cases_refresh

    try:
        async with async_session() as db:
            counts = await ctem_cases_refresh.scheduled_pass(db, deadline=deadline)
        if counts and (counts.get("applied") or counts.get("deferred")):
            logger.info("CTEM cases scheduled recompute: %s", counts)
    except Exception as e:
        logger.warning("CTEM cases scheduled recompute failed: %s", format_exception_message(e))


async def _cases_refresh(_deadline: float) -> None:
    """dev-docs/ctem-cases.md s.4.3: the source recompute on its own interval.

    #4063: one recompute of a large case set takes longer than the pass budget, and a cancelled
    recompute wrote nothing: it runs detached (as the scanner sync does), under its own budget
    :data:`REFRESH_BUDGET_SECONDS` read before each identity, and this pass only starts it.
    """
    if any(not task.done() for task in _REFRESH_TASKS):
        return
    task = asyncio.create_task(_run_cases_refresh(time.monotonic() + REFRESH_BUDGET_SECONDS), name="ctem-cases-refresh")
    _REFRESH_TASKS.add(task)
    task.add_done_callback(_REFRESH_TASKS.discard)


#: The seconds one external attack surface scan may take. The provider reads of a scan take minutes on a real
#: perimeter: under the cycle's :data:`~app.services.ctem.scheduling.pass_budget.PASS_BUDGET_SECONDS` every scan was cancelled at 30 s, its slot backed off
#: (to a day), and no scan completed for days. The scan now runs beside the cycle, bounded by these seconds.
ATTACK_SURFACE_SCAN_SECONDS = 900.0
#: The scan this process runs beside the cycle (``None``: none started), so a tick never starts a second one.
_attack_surface_scan: list[asyncio.Task[None] | None] = [None]


async def _attack_surface(_deadline: float) -> None:
    """CTEM-26: the outside lens, opt-in, its own cadence.

    The due scan runs in a task of its own (:func:`_run_attack_surface_scan`), outside the cycle budget: the
    tick only starts it, and a tick that finds it still running starts nothing. Which scans are due, what a
    scan reads and records, and the backoff after a scan that did not complete are unchanged.
    """
    # #2528: the pass keeps its cadence slot for after a purge of every signal.
    if await _paused():
        return
    running = _attack_surface_scan[0]
    if running is not None and not running.done():
        return
    # A fresh context: the cycle's hard limit and statement counter stay the cycle's, never the scan's.
    _attack_surface_scan[0] = asyncio.create_task(
        _run_attack_surface_scan(), name="ctem-attack-surface-scan", context=contextvars.Context()
    )


async def _run_attack_surface_scan(limit: float | None = None) -> None:
    """One attack surface pass on its own session, cancelled past *limit* seconds (:data:`ATTACK_SURFACE_SCAN_SECONDS`)."""
    from app.core.database import async_session
    from app.services.ctem.scheduling import attack_surface_pass

    seconds = ATTACK_SURFACE_SCAN_SECONDS if limit is None else limit
    try:
        # The cycle's hard limit is not this scan's: a cancellation is read against the scan's own limit.
        with ctem_pass_runs.hard_limit(time.monotonic() + seconds):
            async with async_session() as db:
                counts = await asyncio.wait_for(attack_surface_pass.scheduled_pass(db), timeout=seconds)
        if counts:
            logger.info("CTEM attack surface pass: %s", counts)
    except TimeoutError:
        logger.warning("CTEM attack surface scan stopped past its %ds limit", int(seconds))
    except asyncio.CancelledError:
        raise
    except Exception as e:
        logger.error("CTEM attack surface scan error: %s", format_exception_message(e), exc_info=True)


async def _wiz_findings(deadline: float) -> None:
    """#3925 S3b: Wiz vulnerability findings read on a schedule, off until its source is switched on; batched to the deadline."""
    from app.core.database import async_session
    from app.services.ctem.sources import reads

    if await _paused():
        return
    async with async_session() as db:
        counts = await reads.read_in_pass("wiz", db, deadline)
        if counts:
            logger.info("CTEM Wiz findings pass: %s", counts)


async def _evidence_health(deadline: float) -> None:
    """CTEM-28: evidence decay and blind spots from OpenCRQ, opt-in; #4056: stopped at the deadline, resumed next cycle."""
    from app.core.database import async_session
    from app.services.ctem.scheduling import evidence_health_pass

    if await _paused():
        return
    async with async_session() as db:
        counts = await evidence_health_pass.scheduled_pass(db, deadline=deadline)
        if counts:
            logger.info("CTEM evidence health pass: %s", counts)


async def _exposure_rescan_plans(deadline: float) -> None:
    """#4301: an open close_exposure case is linked to the recurring OpenAEV scan covering its host.

    #6698: first, the listed assets with no case yet are settled on the scans that read them.
    """
    from app.core.database import async_session
    from app.services.ctem.cases import exposure_settle, rescan_plans

    if await _paused():
        return
    counts = await exposure_settle.settle_held(deadline=deadline)
    if counts:
        logger.info("CTEM listed assets read on their port scans: %s", counts)
    async with async_session() as db:
        planned = await rescan_plans.attach_rescan_plans(db, deadline=deadline)
        await db.commit()
        if planned:
            logger.info("CTEM exposure rescan plans: %s case(s) linked to a covering OpenAEV scan", planned)


async def _inventory_evaluation(deadline: float) -> None:
    """#2642: path 6 on the inventory as it stands, daily; #3578: stopped at the deadline, resumed next cycle."""
    from app.core.database import async_session
    from app.services.ctem.scheduling import inventory_staleness_pass

    if await _paused():
        return
    async with async_session() as db:
        counts = await inventory_staleness_pass.scheduled_pass(db, deadline=deadline)
        if counts:
            logger.info("CTEM inventory evaluation: %s", counts)


async def _dependabot_gone(deadline: float) -> None:
    """#4224: the members of Dependabot alerts GitHub deleted (no webhook says so), read daily and closed."""
    from app.core.database import async_session
    from app.services.ctem.sources import reads

    if await _paused():
        return
    async with async_session() as db:
        counts = await reads.read_in_pass("github", db, deadline)
        if counts and (counts.get("closed") or counts.get("errors")):
            logger.info("CTEM Dependabot deleted alerts pass: %s", counts)


async def _ticketing_sync(deadline: float) -> None:
    """#917: the ticket of a mobilized case, its status pulled, the case state pushed."""
    from app.core.config import settings as app_settings
    from app.core.database import async_session
    from app.services.ctem.cases import case_publish
    from app.services.ctem.scoping import pending_events
    from app.services.ctem.ticketing import ticket_sync
    from app.services.ctem.ticketing import ticketing as ctem_ticketing

    if not await ctem_ticketing.sync_due():
        return
    async with async_session() as db:
        pending = pending_events.PendingEvents()
        # #5415: each case commits as it is synced and the pass stops before its deadline, so a pass cut at its
        # budget keeps the pulls already done; the next pass resumes after the last case committed.
        counts = await ticket_sync.sync_cases(
            db,
            events=pending,
            base_url=app_settings.frontend_url,
            deadline=deadline - ctem_ticketing.SYNC_COMMIT_MARGIN,
            commit_each=True,
        )
        await db.commit()
        await case_publish.publish_pending(pending)
        if not counts.get("not_connected"):
            # #5456: the throughput of every pass (walked, skipped_no_ticket, deferred, lap_complete, pass_ms).
            logger.info("CTEM ticketing sync: %s", counts)
    # #4421: a Mobilize decision filed under a ticketing setting that changed since is acted on.
    from app.services.ctem.ticketing import mobilize_premise as ctem_mobilize_premise

    async with async_session() as db:
        pending = pending_events.PendingEvents()
        # Commits after each decision and stops at the pass deadline: a ticket created is never rolled back.
        lifted = await ctem_mobilize_premise.sweep(
            db, events=pending, base_url=app_settings.frontend_url, deadline=deadline
        )
        await case_publish.publish_pending(pending)
        if lifted["lifted"] or lifted["errors"] or lifted["deferred"]:
            logger.info("CTEM Mobilize premise sweep: %s", lifted)


async def _refused_signal_replay(_deadline: float) -> None:
    """#2821: the signals refused while intake was paused, recorded once it reopens (a pause a lost pod left too)."""
    from app.services.ctem.cases import refused_replay
    from app.services.ctem.signals import signal_refused as ctem_signal_refused

    if await _paused():
        return
    await refused_replay.replay()
    # #2880: a purge's snapshot of manual signals its job could not replay (its process restarted).
    await refused_replay.replay(key=ctem_signal_refused.MANUAL_KEY)


async def _scanner_sync(deadline: float) -> None:
    """#3927: each vulnerability scanner's daily export, started detached (the export outlives the budget).

    #3976: the daily cryptographic inventory reads of Wiz and CrowdStrike start on the same tick.
    #3927 slice 3: so does the daily Entra ID Protection read of risky accounts.
    #3927 slice 5: and the daily SecurityScorecard read of tracked suppliers' ratings.
    #5219: and the daily GitHub and GitLab findings reads (``ctem_code_findings_sync``).
    """
    from app.services.ctem.sources import code_findings_sync as ctem_code_findings_sync
    from app.services.ctem.sources import crypto_schedule, reads
    from app.services.ctem.sources import scanner_findings_sync as ctem_scanner_findings

    if await _paused():
        return
    started = await ctem_scanner_findings.scheduled_pass(deadline)
    if started:
        logger.info("CTEM scanner sync started: %s", started)
    # #5219: the GitHub and GitLab findings readers, apart from the repository asset sync.
    code = await ctem_code_findings_sync.scheduled_pass(deadline)
    if code:
        logger.info("CTEM code findings sync started: %s", code)
    crypto = await crypto_schedule.scheduled_pass(deadline)
    if crypto:
        logger.info("CTEM crypto sync started: %s", crypto)
    if await reads.start("entra"):
        logger.info("CTEM Entra ID Protection sync started")
    if await reads.start("securityscorecard"):
        logger.info("CTEM SecurityScorecard sync started")


#: #4642: the monotonic time the exposure findings retention last ran in this process (once an hour at most).
_exposure_retention_at: float | None = None


async def _exposure_findings_retention(deadline: float) -> None:
    """#4642: the exposure findings no path and no destination used, past their retention, deleted (hourly).

    #5204: the owed inventory asset links are resolved first (deliveries, the backfill, re-keyed or removed
    assets), committed on their own, so the retention that follows keeps every finding on an asset.

    #6863: the stored findings whose asset is only what their signal is about go last, once their link was tried.
    """
    import time

    from app.core.database import async_session
    from app.services import exposure_findings
    from app.services.ctem.signals import signal_listeners as ctem_signal_listeners

    global _exposure_retention_at
    if _exposure_retention_at is not None and time.monotonic() - _exposure_retention_at < 3600:
        return
    _exposure_retention_at = time.monotonic()
    from app.services import exposure_finding_assets

    async with async_session() as db:
        linked = await exposure_finding_assets.link_pending(db)
        await db.commit()
    if linked:
        logger.info("Exposure findings asset links resolved: %s", linked)
    async with async_session() as db:
        gone = await exposure_findings.expire_unused(db)
        await db.commit()
    if gone:
        logger.info("Exposure findings expired: %s", gone)
    on_no_asset = await ctem_signal_listeners.delete_subject_findings(deadline)
    if on_no_asset:
        logger.info("Exposure findings on no asset, only on their signal's subject, deleted by kind: %s", on_no_asset)


async def _exposure_finding_states(deadline: float) -> None:
    """#6858: the hourly read of what the findings that arrive by delivery became at their source, detached."""
    from app.services import exposure_finding_states

    if await _paused():
        return
    if await exposure_finding_states.scheduled_pass(deadline):
        logger.info("CTEM finding states check started")


async def _okta_risk(_deadline: float) -> None:
    """#3929: the hourly Okta System Log read of identities at risk, started detached, off until included."""
    from app.services.ctem.sources import reads

    if await _paused():
        return
    if await reads.start("okta"):
        logger.info("CTEM Okta risk sync started")


async def _snyk_issues(_deadline: float) -> None:
    """#3929: the 6-hourly Snyk open issues read, started detached, off until included."""
    from app.services.ctem.sources import reads

    if await _paused():
        return
    if await reads.start("snyk"):
        logger.info("CTEM Snyk issues sync started")


async def _prisma_alerts(_deadline: float) -> None:
    """#3929: the 6-hourly Prisma Cloud open alerts read, started detached, off until included."""
    from app.services.ctem.sources import reads

    if await _paused():
        return
    if await reads.start("prisma_cloud"):
        logger.info("CTEM Prisma Cloud alerts sync started")


async def _validation_platforms(deadline: float) -> None:
    """#6849: the 6-hourly reads of the validation platforms, each started detached, off until included."""
    from app.services.ctem.sources import reads

    if await _paused():
        return
    if started := await reads.scheduled_pass(deadline):
        logger.info("CTEM validation platform reads started: %s", ", ".join(started))


async def _matcher_stack_warm(_deadline: float) -> None:
    """#4152: the case view's matcher stack recomputed here, detached, before it goes cold, never on a view build."""
    from app.services.ctem.cases import cases_source as ctem_cases_source

    if await ctem_cases_source.warm_matcher_stack():
        logger.debug("CTEM matcher stack refresh started")


#: The passes, in the order the tick ran them before #2774 (#2821: the refused-signal replay first; #4152: the
#: matcher stack warm-up last).
PASSES: tuple[tuple[str, Pass], ...] = (
    ("refused-signal replay", _refused_signal_replay),
    ("case expiry", _case_expiry),
    ("new-signal recheck", _new_signal_recheck),
    ("lookup retry", _lookup_retry),
    ("signal inbox", _signal_inbox),
    ("paced case opening", _paced_opening),
    ("case sweep", _case_sweep),
    ("score recheck", _score_recheck),
    ("parked recheck", _parked_recheck),
    ("settled recheck", _settled_recheck),
    ("dropped case catch-up", _drop_catch_up),
    ("atomic test watch", _atomic_test_watch),
    ("re-test watch", _retest_watch),
    ("coverage watchdog", _coverage_watchdog),
    ("detection desk gaps", _detection_desk_gaps),
    ("pir desk case fold", _pir_desk_case_fold),
    ("cases recompute", _cases_refresh),
    ("attack surface", _attack_surface),
    ("wiz findings", _wiz_findings),
    ("evidence health", _evidence_health),
    ("exposure rescan plans", _exposure_rescan_plans),
    ("inventory evaluation", _inventory_evaluation),
    ("dependabot deleted alerts", _dependabot_gone),
    ("ticketing sync", _ticketing_sync),
    ("scanner sync", _scanner_sync),
    ("exposure findings retention", _exposure_findings_retention),
    ("exposure finding states", _exposure_finding_states),
    ("okta risk events", _okta_risk),
    ("snyk issues", _snyk_issues),
    ("prisma cloud alerts", _prisma_alerts),
    ("validation platforms", _validation_platforms),
    ("matcher stack warm-up", _matcher_stack_warm),
)


#: #4703: the tracked id of a pass whose display name does not spell it (``ctem_pass_runs.PASS_NAMES``).
_PASS_ID_OVERRIDES = {"inventory evaluation": "inventory_staleness"}


def pass_id(name: str) -> str:
    """#4703: the stable snake_case id of pass *name* (a display name of :data:`PASSES`), shared by the
    ``ctem_pass_cancelled`` evidence and ``get_ctem_pass_outcomes``; the run-history name when it is tracked."""
    return _PASS_ID_OVERRIDES.get(name, name.replace("-", "_").replace(" ", "_"))


def pass_ids() -> dict[str, str]:
    """#4703: every pass of :data:`PASSES`, ``{id: display name}``, in run order."""
    return {pass_id(name): name for name, _ in PASSES}


def cancel_note(name: str) -> str:
    """#4049: what a cancellation of pass *name* leaves, as the log line and the finding say it."""
    if name in SLOT_RELEASING_PASSES:
        return "its slot was given back, the next cycle runs it again"
    return "what it did not reach waits for its next due run"


def _slot(name: str) -> str:
    return "released" if name in SLOT_RELEASING_PASSES else "kept"


async def _record_cancel(name: str) -> None:
    """#4049, #4076: add one cancellation of pass *name* to its rolling hour. Never raises."""
    try:
        from app.core.redis import redis_client

        client: Any = await redis_client()
        key = f"{CANCELLED_KEY_PREFIX}{name}"
        now = _now()
        await client.zadd(key, {f"{now:.6f}:{uuid.uuid4().hex}": now})
        await client.zremrangebyscore(key, "-inf", now - CANCELLED_WINDOW_SECONDS)
        await client.expire(key, CANCELLED_WINDOW_SECONDS)
    except Exception:
        logger.debug("CTEM pass cancellation of '%s' not counted: Redis unavailable", name, exc_info=True)


async def cancelled_passes(names: tuple[str, ...] | None = None) -> dict[str, dict[str, Any]]:
    """#4049, #4076: each pass cancelled within the rolling hour: ``{name: {count, last_at, slot}}``.

    The count is the cancellations of the last :data:`CANCELLED_WINDOW_SECONDS`, trimmed at each read,
    ``last_at`` the newest one (epoch seconds, as text). Empty without Redis; a pass whose key cannot be
    read (a key of another type) is left out, never raised.
    """
    names = names if names is not None else tuple(name for name, _ in PASSES)
    try:
        from app.core.redis import redis_client

        client: Any = await redis_client()
    except Exception:
        return {}
    out: dict[str, dict[str, Any]] = {}
    cutoff = _now() - CANCELLED_WINDOW_SECONDS
    for name in names:
        key = f"{CANCELLED_KEY_PREFIX}{name}"
        try:
            await client.zremrangebyscore(key, "-inf", cutoff)
            count = int(await client.zcard(key) or 0)
            if count <= 0:
                continue
            newest = await client.zrange(key, -1, -1, withscores=True)
            last_at = str(int(float(newest[0][1]))) if newest else None
        except Exception:
            logger.debug("CTEM pass cancellations of '%s' not read", name, exc_info=True)
            continue
        out[name] = {"count": count, "last_at": last_at, "slot": _slot(name)}
    return out


def pass_budget(name: str) -> float:
    """#4524: the seconds pass *name* may work: :data:`~app.services.ctem.scheduling.pass_budget.PASS_BUDGET_SECONDS`, longer for the new-signal recheck
    while its backlog is high (``ctem_scope_gate_store.new_recheck_budget``); every other pass keeps its own."""
    if name != "new-signal recheck":
        return ctem_pass_budget.PASS_BUDGET_SECONDS
    from app.services.ctem.scoping import scope_gate_store as ctem_scope_gate_store

    return ctem_scope_gate_store.new_recheck_budget(ctem_pass_budget.PASS_BUDGET_SECONDS)


async def run_pass(name: str, call: Pass) -> float:
    """One pass within its deadline; its duration. A pass past the deadline and the grace is cancelled."""
    from app.core.db_stats import db_stats_scope

    started = time.monotonic()
    budget = pass_budget(name)
    deadline = started + budget
    db_stats = None
    try:
        # #6248: the statements the pass sent and the database time they took, logged with its duration.
        with db_stats_scope() as db_stats, ctem_pass_runs.hard_limit(deadline + ctem_pass_budget.PASS_GRACE_SECONDS):
            await asyncio.wait_for(call(deadline), timeout=budget + ctem_pass_budget.PASS_GRACE_SECONDS)
    except TimeoutError:
        logger.warning(
            "CTEM pass '%s' cancelled past its %ds budget: %s",
            name,
            int(budget + ctem_pass_budget.PASS_GRACE_SECONDS),
            cancel_note(name),
        )
        await _record_cancel(name)
    except Exception as e:
        logger.error("CTEM pass '%s' error: %s", name, format_exception_message(e), exc_info=True)
    took = time.monotonic() - started
    if db_stats is not None:
        logger.info("CTEM pass '%s' took %.1fs: %s", name, took, db_stats.text())
    return took


async def run_passes(passes: tuple[tuple[str, Pass], ...] = PASSES) -> dict[str, float]:
    """Every pass once, one after the other; the duration of each. A long cycle is logged with its slowest pass."""
    took = {name: await run_pass(name, call) for name, call in passes}
    total = sum(took.values())
    if took and total > CYCLE_WARNING_SECONDS:
        slowest = max(took, key=lambda name: took[name])
        logger.warning("CTEM background passes took %.1fs, slowest pass '%s' (%.1fs)", total, slowest, took[slowest])
    return took


async def run_cycle() -> bool:
    """One cycle under the lock; True when this process ran it. Without Redis the cycle runs (each pass is idempotent)."""
    token = uuid.uuid4().hex
    redis: Any = None
    try:
        from app.core.redis import redis_client

        redis = await redis_client()
        if not await redis.set(LOCK_KEY, token, nx=True, ex=LOCK_SECONDS):
            return False
    except Exception:
        redis = None
    keeper = asyncio.create_task(_keep_lock(redis, token)) if redis is not None else None
    try:
        await run_passes()
    finally:
        if keeper is not None:
            keeper.cancel()
            await asyncio.wait([keeper])
        if redis is not None:
            try:
                await redis.eval(_UNLOCK_SCRIPT, 1, LOCK_KEY, token)
            except Exception:
                logger.debug("CTEM background passes: lock release failed; it expires by itself", exc_info=True)
    return True


async def _keep_lock(redis: Any, token: str) -> None:
    """#4524 slice 6: extend the cycle lock every :data:`LOCK_REFRESH_SECONDS` while the cycle runs.

    Cancelled when the cycle ends. A failed refresh is logged and tried again at the next beat; a lock
    no longer held by *token* is left alone.
    """
    while True:
        await asyncio.sleep(LOCK_REFRESH_SECONDS)
        try:
            await redis.eval(_EXTEND_SCRIPT, 1, LOCK_KEY, token, LOCK_SECONDS)
        except Exception as e:
            logger.warning("CTEM background passes: lock refresh failed: %s", format_exception_message(e))


async def run_loop(role: str = "web") -> None:
    """The background task: a cycle every :data:`LOOP_SECONDS`, never on the scheduler tick.

    #4191: the worker process runs it (``role="worker"``, ``background_role.run_worker_loops``); the web
    process (``main.py``) runs a cycle only while no live worker holds the work
    (``background_role.web_runs_background_work``), so the passes never share the event loop that
    serves HTTP when a worker is there.
    """
    from app.services.background_role import web_runs_background_work

    while True:
        started = time.monotonic()
        ran = False
        try:
            if role == "worker" or await web_runs_background_work():
                ran = await run_cycle()
        except Exception as e:
            logger.error("CTEM background passes error: %s", format_exception_message(e), exc_info=True)
        await asyncio.sleep(loop_sleep(time.monotonic() - started, ran=ran))


def loop_sleep(elapsed: float, *, ran: bool) -> float:
    """#4524 slice 3: the seconds the loop sleeps after a cycle that took *elapsed* seconds.

    :data:`LOOP_SECONDS`, except after a cycle this process ran while the new-signal backlog is high
    (``ctem_scope_gate_store.new_backlog_high``): then what is left of :data:`LOOP_SECONDS`, never less than
    :data:`BACKLOG_LOOP_MIN_SECONDS`, so a long drain cycle is not followed by a whole cadence of sleep.
    """
    if not ran:
        return LOOP_SECONDS
    from app.services.ctem.scoping import scope_gate_store as ctem_scope_gate_store

    if not ctem_scope_gate_store.new_backlog_high():
        return LOOP_SECONDS
    return max(BACKLOG_LOOP_MIN_SECONDS, LOOP_SECONDS - max(0.0, elapsed))
