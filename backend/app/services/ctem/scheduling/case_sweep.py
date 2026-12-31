# SPDX-License-Identifier: Apache-2.0

"""The scheduled sweep of the cases: its slot, its steps and the cursor that resumes them."""

from __future__ import annotations

import logging
import time
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db_stats import db_stats_scope
from app.models.ctem_case import OPEN_STATES, CtemCase
from app.services.ctem.cases import (
    acceptance_close,
    case_asset_retire,
    case_demo,
    case_drift_declared,
    case_open,
    case_opening,
    case_owner,
    case_publish,
    case_severity,
    case_stall,
    case_title_count,
    case_topics,
    case_unaffected_close,
    coverage_cases,
    cve_case_repair,
    drift_titles,
    duplicate_merge,
    evidence_waits,
    first_measurement_merge,
    product_fix_repair,
    product_labels,
    sweep_pace,
)
from app.services.ctem.cases import data_context_loop as data_loop
from app.services.ctem.core import clock, sweep_round
from app.services.ctem.core.database import is_postgres
from app.services.ctem.core.deadline import past_deadline
from app.services.ctem.core.sweep_round import PassRun
from app.services.ctem.core.system_actor import SYSTEM_ACTOR
from app.services.ctem.risks import case_events
from app.services.ctem.scoping import pending_events
from app.services.ctem.surface import pqc_compliance as compliance

logger = logging.getLogger(__name__)


#: The Redis slot of the scheduled sweep: taken for one cadence window by the tick that runs it.
SWEEP_SLOT_KEY = "ctem:cases:sweep"


async def sweep_due() -> bool:
    """Take the sweep slot for this cadence window; True when this tick runs it (or Redis is unavailable)."""
    try:
        from app.core.redis import redis_client

        client = await redis_client()
        return bool(await client.set(SWEEP_SLOT_KEY, "1", nx=True, ex=sweep_pace.sweep_seconds()))
    except Exception:  # no Redis: every tick sweeps; the sweep is idempotent
        return True


async def release_sweep_slot() -> None:
    """#4049: give the slot back after a sweep that did not complete, so the next tick runs it again. Never raises."""
    try:
        from app.core.redis import redis_client

        client = await redis_client()
        await client.delete(SWEEP_SLOT_KEY)
    except Exception:  # no Redis: no slot was held
        logger.debug("CTEM case sweep slot not released: Redis unavailable", exc_info=True)


#: #4063: the steps of a sweep with a deadline, in their order; the cursor names a step by its index.
SWEEP_STEPS = (
    "opening",
    "owners",
    "retired",
    "declared",
    "sla",
    "merge",
    "labels",
    "announce",
    "evidence waits",
    "stall",
    "data context",
    "deadline risks",
    "titles",
)


#: #4063: the cursor of a sweep stopped at its deadline (``<vertical>`` field: ``<index>:next``, ``<index>:running``
#: or ``<index>:running-again``).
SWEEP_STEP_KEY = "ctem:cases:sweep-step:{vertical}"


#: #4094: the cursor state of a stale step run again: cancelled inside it once more, it is skipped next time.
STEP_RUNNING_AGAIN = "running-again"


async def _write_sweep_step(index: int, state: str, vertical: str = "cyber") -> None:
    """#4063: keep the sweep's cursor. Never raises."""
    try:
        from app.core.redis import redis_client

        client = await redis_client()
        await client.set(SWEEP_STEP_KEY.format(vertical=vertical), f"{index}:{state}", ex=sweep_pace.SWEEP_STEP_SECONDS)
    except Exception:
        logger.debug("CTEM sweep cursor not kept: Redis unavailable", exc_info=True)


async def _clear_sweep_step(vertical: str = "cyber") -> None:
    """#4063: a sweep that ran every step leaves no cursor. Never raises."""
    try:
        from app.core.redis import redis_client

        client = await redis_client()
        await client.delete(SWEEP_STEP_KEY.format(vertical=vertical))
    except Exception:
        logger.debug("CTEM sweep cursor not cleared: Redis unavailable", exc_info=True)


async def _sweep_order(
    vertical: str, current: sweep_round.SweepRound | None = None
) -> tuple[list[int], int | None, int | None]:
    """#4063: the step indexes the sweep runs, from the cursor's step round to the one before it.

    #7486: the steps the *current* round did are left out. Without a cursor no round is under way: it starts again.

    A step left ``running`` (its sweep was cancelled inside it) is moved to the end, so the other
    steps run first. A step left ``running-again`` (#4094: cancelled inside it on two sweeps in a
    row) is skipped this time, so the other steps complete and the cursor clears; the next sweep
    runs it again from the start. Without Redis or a cursor: every step from the first.

    Answers the order, the stale step run again last (``None`` when none) and the skipped step.
    """
    count = len(SWEEP_STEPS)
    start, stale, skipped = 0, None, None
    try:
        from app.core.redis import redis_client

        client = await redis_client()
        raw = await client.get(SWEEP_STEP_KEY.format(vertical=vertical))
        if raw is None and current is not None:
            current.restart()
        if raw is not None:
            text_value = raw.decode() if isinstance(raw, bytes) else str(raw)
            index_text, _sep, state = text_value.partition(":")
            index = int(index_text)
            if 0 <= index < count:
                start = index
                if state == "running":
                    stale = index
                elif state == STEP_RUNNING_AGAIN:
                    skipped = index
    except Exception:
        logger.debug("CTEM sweep cursor unreadable; the sweep starts from its first step", exc_info=True)
    done = current.done if current is not None else set()
    # Cancelled once its step was committed, a sweep left it marked as running: it is done.
    stale = None if stale is not None and SWEEP_STEPS[stale] in done else stale
    skipped = None if skipped is not None and SWEEP_STEPS[skipped] in done else skipped
    order = [(start + offset) % count for offset in range(count)]
    order = [i for i in order if SWEEP_STEPS[i] not in done]
    if stale is not None:
        logger.warning(
            "CTEM sweep of %s: step '%s' did not end within the last sweep's budget; it runs last this time",
            vertical,
            SWEEP_STEPS[stale],
        )
        order = [*(i for i in order if i != stale), stale]
    if skipped is not None:
        logger.warning(
            "CTEM sweep of %s: step '%s' was cancelled inside it on two sweeps in a row; it is skipped this time "
            "and the next sweep runs it again",
            vertical,
            SWEEP_STEPS[skipped],
        )
        order = [i for i in order if i != skipped]
    return order, stale, skipped


#: #4084: the time a step forced past the sweep's deadline (``min_steps``) may still spend, for the steps
#: that read a deadline; well under the pass grace (pass_budget.PASS_GRACE_SECONDS).
FORCED_STEP_SECONDS = 5.0


#: #5584 reopen: the time the budgeted sweep gives the control folds before its steps.
CONTROL_FOLD_SECONDS = 5.0


#: The most SLA breaches one sweep raises, the most urgent first (#6869): each can start an agent run, and an
#: upgrade that clears old breach marks must not raise them all at once. The next sweep raises the rest.
SLA_BREACHES_PER_SWEEP = 25


async def _sweep_data_context(
    db: AsyncSession, *, vertical: str, now: datetime, deadline: float | None, run: PassRun | None = None
) -> int:
    """The data context pass (#5473) in a savepoint: a failure is logged, the rest of the sweep stands."""
    try:
        if is_postgres(db):
            async with db.begin_nested():
                return await data_loop.sweep(db, vertical=vertical, now=now, deadline=deadline, run=run)
        return await data_loop.sweep(db, vertical=vertical, now=now, deadline=deadline, run=run)
    except Exception:
        logger.exception("CTEM sweep: the data context pass failed, it runs again at the next tick")
        return 0


async def _sweep_deadline_risks(db: AsyncSession, *, events: pending_events.PendingEvents | None, now: datetime) -> int:
    """The post-quantum deadline pass (#3975) in a savepoint: a failure is logged, the rest of the sweep stands."""
    pending = pending_events.PendingEvents() if events is not None else None
    try:
        if is_postgres(db):
            async with db.begin_nested():
                raised = await compliance.sweep_deadline_risks(db, events=pending, now=now)
        else:
            raised = await compliance.sweep_deadline_risks(db, events=pending, now=now)
    except Exception:
        logger.exception("CTEM sweep: the post-quantum deadline pass failed, it runs again at the next tick")
        return 0
    if events is not None and pending is not None:
        events.items.extend(pending.items)
        events.frames.extend(pending.frames)
        events.verticals.update(pending.verticals)
    return raised


async def sweep(
    db: AsyncSession,
    *,
    vertical: str = "cyber",
    events: pending_events.PendingEvents | None = None,
    now: datetime | None = None,
    deadline: float | None = None,
    min_steps: int = 0,
    progress: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """The scheduled pass: open the cases of waiting confirmed signals, close the cases of retired assets,
    escalate SLA breaches.

    Without *deadline* (a manual or test call) every step runs and the caller commits.

    With *deadline* (a ``time.monotonic()`` value, #2774, #4063) the sweep is a list of steps
    (:data:`SWEEP_STEPS`) read against the deadline before each one: each step is committed and its
    events raised as soon as it ends, so a stop or a cancellation never rolls back the steps done; past
    the deadline the sweep stops, keeps the next step in the Redis cursor :data:`SWEEP_STEP_KEY` and
    answers ``stopped_at_step`` in its counts; the next sweep resumes from that step and runs only the steps
    the round still owes (#7486, :class:`sweep_round.SweepRound`): a round is complete once each step ran, in
    however many sweeps, and starts over with every step one cadence after its start. ``steps_done`` counts the
    steps of this sweep, ``round_steps_done`` those of the round. A step still marked running at the next
    sweep (cancelled past the grace) is run last, after the others, so one slow step never starves the rest.
    The opening step also reads the deadline before every waiting signal.

    *min_steps* (#4084): the first *min_steps* steps run even past the deadline, so a caller whose
    earlier work spent the budget still moves the cursor on every call and every step runs in turn.

    *progress* (#6628, when given, with a deadline) is kept current with the ``step`` under way and the
    ``steps_done``, so a sweep cancelled past its budget still says where it was. The control fold before the
    first step is named ``control fold`` and is no step. ``db`` in it, and in the counts of a sweep with a deadline,
    gives the SQL statements and the milliseconds in the database of each step that sent any (#7486).

    While an administrator paused case opening (#1951, services/ctem/cases/case_opening.py) the
    waiting signals stay confirmed with no case; the SLA, announce and stall passes still run.
    """
    now = now or datetime.now(UTC)
    counts: dict[str, Any] = {
        "opened": 0,
        "joined": 0,
        "skipped": 0,
        "sla_breached": 0,
        "announced": 0,
        "stalled": 0,
        "retired": 0,
        "unaffected": 0,
        "declared": 0,
        "owned": 0,
        "merged": 0,
        "labelled": 0,
        "repaired": 0,
        "evidence_waits": 0,
        "deadline_risks": 0,
        "data_context_read": 0,
        "demo_cards_expired": 0,
        "titles_recounted": 0,
        "exposures_retitled": 0,
    }
    postgres = is_postgres(db)
    # #2558: every writer that takes several key locks (this sweep, a drain pass, a recompute) holds the
    # vertical's writer lock first, so their key locks never cross; a listener takes one key lock only.
    # The try form (#2555): when a drain pass or a recompute holds it, the sweep never waits on it; the
    # opening and duplicate passes wait for the next tick and the other passes run now.
    # #4063: with a deadline each step commits, which releases the transaction-scoped lock, so the
    # opening and merge steps take it again for their own transaction.
    writer = True
    if deadline is None:
        writer = not postgres or await case_opening.try_vertical_lock(db, vertical)
        if not writer:
            logger.info(
                "CTEM sweep of %s: the writer lock is busy, opening and duplicate merge wait for the next tick",
                vertical,
            )

    async def _writer() -> bool:
        if deadline is None or not postgres:
            return writer
        taken = await case_opening.try_vertical_lock(db, vertical)
        if not taken:
            logger.info("CTEM sweep of %s: the writer lock is busy, this step waits for the next sweep", vertical)
        return taken

    async def _opening() -> None:
        if await _writer() and await case_opening.may_open_waiting(db, vertical):
            await case_open.open_waiting(
                db, vertical=vertical, events=events, now=now, counts=counts, deadline=deadline
            )

    # #6596, #6914: the steps that stopped at their deadline with work left. Every step bounded by its deadline says
    # so here but the opening: the paced opening pass opens the signals it left within the minute.
    cut: set[str] = set()
    # #6914: where the steps run as a round go on, kept once the step is committed.
    places: dict[str, sweep_round.Place] = {}

    async def _round(step: str, *passes: Callable[[PassRun], Awaitable[None]]) -> None:
        """Run the passes of *step* from where the last sweep was cut (without a deadline: all of them).

        A round that took several sweeps and ended waits for this sweep to complete before the next one starts:
        started again at once, it would take the time of the other steps and no sweep would ever complete.
        """
        place = await sweep_round.read_place(vertical, step) if step_deadline[0] is not None else None
        if place is not None and place.ended(len(passes)):
            return
        stopped = await sweep_round.go_on(place, passes)
        if stopped is not None:
            cut.add(step)
            places[step] = stopped
        elif place is not None:
            places[step] = sweep_round.Place(len(passes))

    async def _owners() -> None:
        # #2452, #2560: an open case never waits with no owner, and the system-set owners are re-routed
        # to the asset group owner once (capped batch, no platform event).
        # #6596: bounded by the step's deadline, each case committed as it is routed.
        counts["owned"] = await case_owner.backfill_owners(db, now=now, actor=SYSTEM_ACTOR, deadline=step_deadline[0])
        # Its batch says nothing of the cases left: past the deadline, some may be.
        if past_deadline(step_deadline[0]):
            cut.add("owners")

    async def _retired() -> None:
        async def _assets(run: PassRun) -> None:
            # ctem-autoresolve-archived-asset: a case on an asset the inventory archived or removed closes, its
            # decisions cancelled, before the SLA pass escalates it.
            # #4094: bounded by the step's deadline, like the declared step.
            counts["retired"] = await case_asset_retire.close_retired_asset_cases(
                db, events=events, now=now, deadline=step_deadline[0], run=run
            )

        async def _unaffected(run: PassRun) -> None:
            # #5772: a patch case no member of which is exposed (product not seen, on the fix, or stale past
            # the profile's threshold with no live twin) resolves not relevant, its decisions cancelled.
            counts["unaffected"] = await case_unaffected_close.close_unaffected_patch_cases(
                db, events=events, now=now, deadline=step_deadline[0], run=run
            )

        async def _accepted(run: PassRun) -> None:
            # #6841: a case accepted as a risk with nothing left open, whenever its members closed, resolves too.
            fixed = await acceptance_close.close_fixed_acceptances(
                db, events=events, now=now, deadline=step_deadline[0], run=run
            )
            if fixed:
                logger.info("CTEM: %d case(s) accepted as a risk resolved, nothing left open", fixed)

        # #6914: the three share the step's deadline, so the step goes on at the pass it was cut in.
        await _round("retired", _assets, _unaffected, _accepted)

    async def _declared() -> None:
        async def _hosts(run: PassRun) -> None:
            # #4026: a drift case on a host the inventory declares since closes (or proposes its close to its gate).
            # #4084: bounded by the step's deadline and never waiting on a case row another writer holds.
            counts["declared"] = await case_drift_declared.close_declared_drift_cases(
                db, events=events, now=now, deadline=step_deadline[0], run=run
            )

        await _round("declared", _hosts)

    async def _sla() -> None:
        rows = (
            (
                await db.execute(
                    select(CtemCase)
                    .where(
                        CtemCase.state.in_(OPEN_STATES),
                        # No SLA runs on a demo case (#3475).
                        CtemCase.demo.is_(False),
                        CtemCase.sla_due_at.is_not(None),
                        CtemCase.sla_due_at <= now,
                        CtemCase.sla_breached_at.is_(None),
                        # An unproven case's SLA is indicative only (#4312).
                        CtemCase.sla_provisional.is_(False),
                    )
                    .order_by(CtemCase.severity.asc().nulls_last(), CtemCase.sla_due_at.asc(), CtemCase.id)
                    .limit(SLA_BREACHES_PER_SWEEP)
                )
            )
            .scalars()
            .all()
        )
        for case in rows:
            if not case_severity.breached(case, now):
                continue
            case.sla_breached_at = now
            db.add(
                case_events.case_event(
                    case.id, SYSTEM_ACTOR, "sla_breached", now, to_value=case.severity, reason="SLA breached"
                )
            )
            counts["sla_breached"] += 1
            if events is not None:
                # #6869: one id per SLA date, so the breach of a later SLA is never dropped as a repeat.
                sla = clock.as_utc(case.sla_due_at)
                marker = f"sla:{sla.isoformat()}" if sla else "sla"
                events.add(
                    case_topics.CASE_SLA_BREACHED,
                    pending_events.case_data(case),
                    pending_events.event_id_of(case_topics.CASE_SLA_BREACHED, case, marker),
                )
                events.frame(case, "sla_breached", now)

    async def _merge() -> None:
        # #6914: a merged case leaves the list, so a cut pass needs no case to go on after.
        # #4094: the merges stop before the next group past the step's deadline.
        async def _duplicates(run: PassRun) -> None:
            counts["merged"] = await duplicate_merge.merge_open_duplicates(
                db, vertical=vertical, events=events, now=now, deadline=step_deadline[0], run=run
            )

        async def _first_measurements(run: PassRun) -> None:
            # #3202: the per-asset first-measurement cases opened before the roll-up join their group's case.
            counts["merged"] += await first_measurement_merge.merge_first_measurement_cases(
                db, vertical=vertical, events=events, now=now, deadline=step_deadline[0], run=run
            )

        async def _coverage(run: PassRun) -> None:
            # #5587: the per-device coverage cases opened before the roll-up join their cause's case.
            counts["merged"] += await coverage_cases.merge_coverage_cases(
                db, vertical=vertical, events=events, now=now, deadline=step_deadline[0], run=run
            )

        if await _writer():
            await _round("merge", _duplicates, _first_measurements, _coverage)

    async def _labels() -> None:
        counts["labelled"] = await product_labels.backfill_product_labels(db)
        # #4213: the open CVE cases stored before #3949 / #3954 take the label and per-line fixes of their signals.
        counts["repaired"] = await cve_case_repair.repair_cve_cases(db, vertical=vertical, now=now)
        # #4331: every open CVE patch case takes one fix per affected product (signals and OpenCTI).
        counts["repaired"] += await product_fix_repair.repair_product_fixes(db, vertical=vertical, now=now)

    async def _announce() -> None:
        counts["announced"] = await case_publish.announce_unannounced(db, events=events, now=now)

    async def _evidence_waits() -> None:
        # A case parked on an evidence request waits on a person, never in Analyzing; an answered one resumes.
        counts["evidence_waits"] = await evidence_waits.sweep_evidence_waits(db, now=now)

    async def _stall() -> None:
        # #1736: an open case no gate and no reminder waits on is raised once per stall window.
        counts["stalled"] = await case_stall.sweep_stalled(db, events=events, now=now, actor=SYSTEM_ACTOR)
        # #4385: a demo copy's gate card left unanswered past its lifetime is cancelled with a note on the copy.
        counts["demo_cards_expired"] = await case_demo.expire_demo_cards(db, now=now)

    async def _data_context() -> None:
        async def _read(run: PassRun) -> None:
            # #5473: the open cryptography migration cases read their data context from the owner's sources.
            counts["data_context_read"] = await _sweep_data_context(
                db, vertical=vertical, now=now, deadline=step_deadline[0], run=run
            )

        await _round("data context", _read)

    async def _deadline_risks() -> None:
        # #3975: an open post-quantum readiness case covering a requirement at risk or overdue raises a decision.
        counts["deadline_risks"] = await _sweep_deadline_risks(db, events=events, now=now)

    async def _titles() -> None:
        # #6683: a title that ends with a device count follows the case, the inventory's later merges included.
        async def _exposures(run: PassRun) -> None:
            # #6700: first, since it is a few reads and the recount may use the whole deadline.
            counts["exposures_retitled"] = await drift_titles.retitle_open_drift_cases(
                db, vertical=vertical, events=events, now=now, deadline=step_deadline[0], run=run
            )

        async def _counts(run: PassRun) -> None:
            counts["titles_recounted"] = await case_title_count.recount_open_titles(
                db, vertical=vertical, events=events, now=now, deadline=step_deadline[0], run=run
            )

        await _round("titles", _exposures, _counts)

    # #4084: the deadline the step running now reads (the sweep's own, or a forced step's floor).
    step_deadline: list[float | None] = [deadline]

    steps = {
        "opening": _opening,
        "owners": _owners,
        "retired": _retired,
        "declared": _declared,
        "sla": _sla,
        "merge": _merge,
        "labels": _labels,
        "announce": _announce,
        "evidence waits": _evidence_waits,
        "stall": _stall,
        "data context": _data_context,
        "deadline risks": _deadline_risks,
        "titles": _titles,
    }
    if deadline is None:
        for step in steps.values():
            await step()
        return counts

    #: #7486: what each step sent to the database: the time of a sweep far from it is the number of its statements.
    sent: dict[str, dict[str, float | int]] = {}
    counts["db"] = sent

    def _at(step: str, done: int) -> None:
        if progress is not None:
            progress.update(step=step, steps_done=done)

    @contextmanager
    def _counted(step: str) -> Iterator[None]:
        with db_stats_scope() as stats:
            try:
                yield
            finally:  # A step cancelled inside is counted too.
                if stats.statements:
                    sent[step] = {"statements": stats.statements, "ms": round(stats.seconds * 1000)}
                    if progress is not None:
                        progress["db"] = sent

    # #5584 reopen: the per-device control cases fold onto their control before the steps, on a floor of
    # their own, so a sweep that stops partial at its deadline still completes that repair (what the floor
    # leaves, the next sweep folds first again).
    _at("control fold", 0)
    with _counted("control fold"):
        if await _writer():
            folded = await duplicate_merge.merge_device_control_cases(
                db, vertical=vertical, events=events, now=now, deadline=time.monotonic() + CONTROL_FOLD_SECONDS
            )
            if folded:
                counts["merged"] += folded
                await db.commit()
                await case_publish.publish_pending(events)
    current = await sweep_round.read_round(vertical) or sweep_round.SweepRound()
    order, stale, skipped = await _sweep_order(vertical, current)
    counts["round_steps_done"] = len(current.done)
    if skipped is not None:
        counts["skipped_step"] = skipped
    for position, index in enumerate(order):
        at = time.monotonic()
        # #4084: a step forced past the deadline (min_steps) gets a short floor of its own, so a step that
        # reads its deadline does some work instead of none, and still ends well inside the pass grace.
        step_deadline[0] = max(deadline, at + FORCED_STEP_SECONDS) if at >= deadline else deadline
        if position >= min_steps and at >= deadline:
            await _write_sweep_step(index, "next", vertical)
            counts["stopped_at_step"] = index
            counts["steps_done"] = position
            logger.info(
                "CTEM sweep of %s stopped at its deadline before step '%s' (%d of %d done); the next sweep resumes there",
                vertical,
                SWEEP_STEPS[index],
                position,
                len(order),
            )
            return counts
        _at(SWEEP_STEPS[index], position)
        # #4094: the stale step run again is marked so, so a second cancellation inside it skips it next time.
        await _write_sweep_step(index, STEP_RUNNING_AGAIN if index == stale else "running", vertical)
        with _counted(SWEEP_STEPS[index]):
            await steps[SWEEP_STEPS[index]]()
            await db.commit()
        # The step is done once committed: a cancellation from here on counts it.
        _at(SWEEP_STEPS[index], position + 1)
        if (place := places.get(SWEEP_STEPS[index])) is not None:
            # #6914: only now, or a cancelled step would skip the cases whose close was rolled back. The mark of an
            # ended round lasts one cadence at most, so a sweep that never completes still runs the step again.
            lasts = sweep_round.PLACE_SECONDS if SWEEP_STEPS[index] in cut else sweep_pace.sweep_seconds()
            await sweep_round.keep_place(vertical, SWEEP_STEPS[index], place, seconds=lasts)
        if SWEEP_STEPS[index] not in cut:
            # #7486: the round owes it no more. A cut step stays owed: it runs again after the others.
            current.done.add(SWEEP_STEPS[index])
            counts["round_steps_done"] = len(current.done)
            await sweep_round.keep_round(vertical, current, seconds=sweep_pace.sweep_seconds())
        await case_publish.publish_pending(events)
    left = next((index for index in order if SWEEP_STEPS[index] in cut), None)
    if left is not None:
        # #6596, #6914: run last and out of time, a step has work left: the sweep is not complete, so the next
        # cycle goes on with it instead of one cadence later.
        await _write_sweep_step(left, "next", vertical)
        counts["stopped_at_step"] = left
        counts["steps_done"] = len(order)
        logger.info(
            "CTEM sweep of %s: step '%s' was cut at the deadline with work left; the next sweep goes on there",
            vertical,
            SWEEP_STEPS[left],
        )
        return counts
    await _clear_sweep_step(vertical)
    await sweep_round.keep_round(vertical, None)
    # Every step of the round, those an earlier sweep ended included: a mark left would skip one in the next round.
    for step_name in current.done:
        await sweep_round.keep_place(vertical, step_name, None)
    # #4084: a complete sweep says so in its counts, so its log line proves every step ran.
    counts["steps_done"] = len(order)
    return counts
