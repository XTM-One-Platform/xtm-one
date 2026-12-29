# SPDX-License-Identifier: Apache-2.0

"""Synchronising the tickets of cases."""

from __future__ import annotations

import time
from datetime import UTC, datetime
from typing import cast

from sqlalchemy.ext.asyncio import AsyncSession

from app.services.ctem.cases import case_publish
from app.services.ctem.scoping import pending_events
from app.services.ctem.ticketing import ticketing as ctem_ticketing
from app.services.ctem.ticketing.ticket_contract import TicketingAdapter


async def sync_cases(
    db: AsyncSession,
    *,
    events: pending_events.PendingEvents | None = None,
    base_url: str = "",
    now: datetime | None = None,
    deadline: float | None = None,
    commit_each: bool = False,
) -> dict[str, int]:
    """Sync the cases of the primary organization with their ticketing targets.

    The caller commits, except with *commit_each* (the scheduled pass, #5415): each case
    is committed and its events published as soon as it is synced, the walk resumes after
    the last case committed by the previous pass (a cursor in Redis) and wraps to the first
    cases, so a pass cut at its budget keeps what it pulled and the next one reaches the
    others. Stops before the next case once ``time.monotonic()`` reaches *deadline*; the
    cases left are counted ``deferred``.

    Pulls the status of every managed ticket (ServiceNow has no push: this is
    its inbound) and pushes the case state to the ticket when they disagree.
    It never opens a ticket: that is the Mobilization role's gated call
    (``sync_one`` with ``create``, gate ``ctem.mobilize``), so no case gets a
    ticket without its Mobilize decision. No ticketing declared: nothing to
    do, counted as ``not_connected``.
    """
    from app.services.organization import profile as oc

    now = now or datetime.now(UTC)
    started = time.monotonic()
    counts = {"created": 0, "pulled": 0, "pushed": 0, "retest": 0, "errors": 0, "deferred": 0, "not_connected": 0}
    row = await oc.current_version(db)
    if row is None:
        counts["not_connected"] = 1
        return counts
    from app.services.ctem.ticketing import case_cleanup, label_cleanup
    from app.services.ctem.ticketing import ticket_behaviors as tb
    from app.services.ctem.ticketing.ticketing_targets import uses_team_behaviors

    behaviors = await tb.load(db, row.organization_id)
    routed = uses_team_behaviors(behaviors)
    default = behaviors.default()
    adapter = await ctem_ticketing.adapter_for(db, target=default) if default is not None else ctem_ticketing.NOT_CONNECTED
    if isinstance(adapter, str) and not routed:
        counts["not_connected"] = 1
        return counts
    sync = default.sync if default is not None else None
    integration = default.integration if default is not None else ""
    # #5456: each behaviour's adapter (integration row, credential, Jira site) is resolved once per pass.
    adapters: dict[tuple[str, str], TicketingAdapter | str] = {}
    if default is not None:
        adapters[(default.id, "")] = adapter
    counts.update(walked=0, skipped_no_ticket=0)
    cursor = await ctem_ticketing.read_sync_cursor() if commit_each else None
    # #6227: the lap this pass belongs to; a walk that reaches a case at or before the cursor wrapped: a lap ended.
    lap = await ctem_ticketing.read_sync_lap() if commit_each else None
    # #6271: a shared ticket already read in this lap for another of its cases is not read again.
    read_after = lap.started_at if lap is not None else None
    wrapped = False
    budget = ctem_ticketing.DescriptionBudget()
    cleanup = label_cleanup.LabelCleanup()
    cases = await ctem_ticketing._sync_batch(db, row.organization_id, cursor)
    for index, case in enumerate(cases):
        if deadline is not None and ctem_ticketing._monotonic() >= deadline:
            counts["deferred"] = len(cases) - index
            break
        counts["walked"] += 1
        if cursor is not None and case.id <= cursor:
            wrapped = True
        if commit_each:
            await case_cleanup.clean_case(db, case, behaviors, adapters, cleanup, now=now, deadline=deadline)
        if not ctem_ticketing.has_sync_work(case, now, adopt=not routed):
            # #5456: a retired or detached ticket only, or a creation retry not due yet: no routing, no adapter.
            counts["skipped_no_ticket"] += 1
            if commit_each:
                await ctem_ticketing.write_sync_cursor(case.id)
            continue
        if routed:
            # #5153: one ticket per (case, target) across the named targets.
            outcome = await ctem_ticketing.sync_case_routed(
                db,
                case,
                behaviors,
                base_url=base_url,
                events=events,
                now=now,
                adapters=adapters,
                read_after=read_after,
                budget=budget,
            )
        else:
            outcome = await ctem_ticketing.sync_case(
                db,
                case,
                cast(TicketingAdapter, adapter),
                sync,
                integration=integration,
                base_url=base_url,
                events=events,
                now=now,
                read_after=read_after,
                budget=budget,
            )
        if outcome.action == "created":
            counts["created"] += int(outcome.created)
        elif outcome.action == "pushed":
            counts["pushed"] += int(outcome.updated or outcome.created)
        elif outcome.action == "pulled":
            counts["pulled"] += 1
        counts["errors"] += int(bool(outcome.error))
        counts["retest"] += int(outcome.retest_requested)
        if commit_each:
            # #5415: what this case pulled is kept even if the pass is cancelled at the next one.
            await db.commit()
            await case_publish.publish_pending(events)
            await ctem_ticketing.write_sync_cursor(case.id)
    # #5456: a batch shorter than SYNC_BATCH walked to its end holds every ticketed case: one pass made the lap.
    counts["lap_complete"] = int((len(cases) < ctem_ticketing.SYNC_BATCH and not counts["deferred"]) or wrapped)
    if commit_each:
        advanced = ctem_ticketing.next_lap(lap, now, ended=bool(counts["lap_complete"]))
        if advanced is not None:
            await ctem_ticketing.write_sync_lap(advanced)
    if cleanup.done:
        counts["labels_checked"] = cleanup.done
    counts["pass_ms"] = int((time.monotonic() - started) * 1000)
    return counts
