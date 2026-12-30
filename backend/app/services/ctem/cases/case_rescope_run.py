# SPDX-License-Identifier: Apache-2.0

"""Re-scoping a case and the daily pass over blind spots."""

from __future__ import annotations

import logging
import time
import uuid
from collections import Counter, defaultdict
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ctem_case import OPEN_STATES
from app.models.ctem_signal import CtemSignal
from app.services.ctem.assets import live_devices
from app.services.ctem.cases import (
    case_delete,
    case_publish,
    case_title_count,
    case_topics,
    close_cancel,
    coverage_case,
    coverage_cases,
    member_ends,
    side_finding_record,
)
from app.services.ctem.cases import case_rescope as ctem_case_rescope
from app.services.ctem.cases import case_side_findings as side
from app.services.ctem.core import system_actor
from app.services.ctem.risks import case_events
from app.services.ctem.scoping import case_history, open_cases, pending_events, person_choice
from app.services.ctem.signals import case_link

logger = logging.getLogger(__name__)


async def rescope(
    db: AsyncSession,
    *,
    organization_id: uuid.UUID,
    trigger_paths: list[str] | None = None,
    states: list[str] | None = None,
    case_ids: list[uuid.UUID] | None = None,
    dry_run: bool = True,
    cursor: str | None = None,
    limit: int | None = None,
    seconds: float | None = None,
    reason: str | None = None,
    actor: str | None = None,
    clock: Any = time.monotonic,
    now: datetime | None = None,
    record_sources: tuple[str, ...] = (),
    only: frozenset[str] = frozenset(),
) -> dict[str, Any]:
    """Re-scope the matched open cases; see the module rule. ``ValueError`` on a bad filter or cursor.

    *record_sources* (#4210): only inventory records of those sources may close a case. *only* (#7327):
    only a member that no longer holds for one of those reasons counts.
    """
    from app.services.organization import profile as org_context

    paths = list(dict.fromkeys(trigger_paths or member_ends.RESCOPED_PATHS))
    unknown = [p for p in paths if p not in member_ends.RESCOPED_PATHS]
    if unknown:
        raise ValueError(
            f"trigger_path {unknown[0]!r} has no re-scope rule yet: one of {', '.join(member_ends.RESCOPED_PATHS)}"
        )
    wanted = list(dict.fromkeys(states or OPEN_STATES))
    closed_states = [s for s in wanted if s not in OPEN_STATES]
    if closed_states:
        raise ValueError(f"state {closed_states[0]!r} is not an open state: one of {', '.join(OPEN_STATES)}")
    after = ctem_case_rescope._cursor(cursor)
    size = max(1, min(int(limit or ctem_case_rescope.PAGE), ctem_case_rescope.PAGE))
    at = now or datetime.now(UTC)
    deadline = clock() + (ctem_case_rescope.DEADLINE_SECONDS if seconds is None else max(0.0, float(seconds)))
    version, profile = await org_context.current_profile(db, organization_id)
    surface = getattr(profile, "attack_surface", None)
    stale_days = int(
        getattr(surface, "stale_after_days", live_devices.DEFAULT_STALE_DAYS) or live_devices.DEFAULT_STALE_DAYS
    )
    total, cases = await ctem_case_rescope._case_page(
        db,
        organization_id=organization_id,
        paths=paths,
        states=wanted,
        case_ids=list(case_ids or []),
        after=after,
        size=size + 1,
    )
    more = len(cases) > size
    cases = cases[:size]
    members = await ctem_case_rescope._open_members(db, [c.id for c in cases])
    signal_ids: list[uuid.UUID] = []
    for rows in members.values():
        for m in rows:
            if m.source == case_link.SIGNAL_SOURCE:
                try:
                    signal_ids.append(uuid.UUID(m.external_id))
                except ValueError:
                    continue
    signals = await ctem_case_rescope._signals(db, signal_ids)
    every = list(signals.values())
    records = await ctem_case_rescope._records(db, organization_id, every)
    hosts = await ctem_case_rescope._hosts(db, organization_id, every)
    sync_ids = await ctem_case_rescope._sync_ids(db)
    drift = await ctem_case_rescope._drift_context(db, organization_id, profile) if "surface_drift" in paths else None
    coverage = await ctem_case_rescope._coverage_context(db, organization_id, every) if "blind_spot" in paths else None
    live = (
        await ctem_case_rescope._live_devices(db, organization_id, records, at, stale_days)
        if "stale_asset" in paths
        else {}
    )
    looks = (
        await ctem_case_rescope._looks(db, organization_id, records, at, stale_days) if "stale_asset" in paths else None
    )
    pending = pending_events.PendingEvents()
    closing: list[str] = []
    proposing: list[str] = []
    #: #4381: the closes made through a gate held by a person, on source evidence (counted in closing too).
    through_held: list[str] = []
    kept: list[str] = []
    #: #6854: the cases kept open that lost members, and how many members.
    thinned: list[str] = []
    members_closed = 0
    by_reason: Counter[str] = Counter()
    kept_by_reason: Counter[str] = Counter()
    by_path: Counter[str] = Counter()
    gates_cancelled = labels_refreshed = read = refiled = 0
    version_no = getattr(version, "version", None)
    lead = ctem_case_rescope.clip_at_word(
        f"{ctem_case_rescope.EVIDENCE_LEAD}: {(reason or '').strip()}".rstrip(": "), 200
    )
    for index, case in enumerate(cases):
        if index and clock() >= deadline:
            break
        read += 1
        rows = members.get(case.id, [])
        mine = [
            signals[m.external_id] for m in rows if m.source == case_link.SIGNAL_SOURCE and m.external_id in signals
        ]
        others = len(rows) - len(mine)
        verdicts = [
            ctem_case_rescope.narrowed(
                ctem_case_rescope.decide_member(
                    s,
                    records=records,
                    sync_ids=sync_ids,
                    hosts=hosts,
                    now=at,
                    stale_days=stale_days,
                    drift=drift,
                    coverage=coverage,
                    record_sources=record_sources,
                    validations=getattr(case, "validations", None),
                    live=live,
                    looks=looks,
                ),
                only,
            )
            for s in mine
        ]
        closes, why = ctem_case_rescope.case_outcome(bool(getattr(case, "validation_plan", False)), verdicts, others)
        by_path[case.trigger_path] += 1
        if not closes:
            kept.append(str(case.id))
            kept_by_reason[why] += 1
            # #7337: a member a person opened the case on ends with the case, never on a verdict.
            ended = [
                e
                for e in ctem_case_rescope.ended_members(why, mine, verdicts)
                if not person_choice.opened_by_person(e[0])
            ]
            gone = len(ended)
            if ended and not dry_run:
                gone = await _close_ended_members(
                    db,
                    organization_id,
                    case.id,
                    ended,
                    actor=actor or system_actor.SYSTEM_ACTOR,
                    at=at,
                    pending=pending,
                )
            if gone:
                members_closed += gone
                thinned.append(str(case.id))
            if not dry_run:
                labels_refreshed += ctem_case_rescope._relabel(mine, records, at, stale_days)
                title = ctem_case_rescope.refreshed_title(case.title)
                if title:
                    case.title = title
                    labels_refreshed += 1
                if coverage is not None and any(v.reason == ctem_case_rescope.AGENT_NOT_IN_USE for v in verdicts):
                    refiled += await ctem_case_rescope._refile_for_executor(
                        db, pending, case, coverage.mode, actor=actor, now=at
                    )
            continue
        lines = [v.evidence for v in verdicts if v.evidence]
        held = await ctem_case_rescope._gate_holds(db, case)
        chosen = person_choice.any_opened_by_person(mine)
        if chosen or (held and not ctem_case_rescope.proven_by_source(verdicts)):
            # #4201: a gate that waits for a person is never bypassed on a judgement (the sweep's rule,
            # #3802 / #4194): the close is proposed in the case history, the person decides. A close every
            # member's own source proves resolves through the held gate (#4381). #7337: a case a person opened is
            # never closed here, only proposed.
            proposing.append(str(case.id))
            if not dry_run:
                await ctem_case_rescope._propose_close(
                    db,
                    case,
                    reason=f"{ctem_case_rescope.EVIDENCE_LEAD}: no longer holds: {why}; " + "; ".join(lines),
                    resolution=ctem_case_rescope.close_resolution(why),
                    now=at,
                )
            continue
        by_reason[why] += 1
        closing.append(str(case.id))
        if held:
            through_held.append(str(case.id))
        if dry_run:
            continue
        locked = await open_cases.locked_case(db, case.id)
        if locked is None or locked.state not in OPEN_STATES or locked.validation_plan:
            closing.pop()
            by_reason[why] -= 1
            if held:
                through_held.pop()
            continue
        # #4994: the case's side findings become signals before the close; one that cannot be recorded
        # turns the close into a proposed close, the reason in the history.
        recorded: list[Any] = []
        unrecorded = await side_finding_record.record_pending_before_close(
            db, locked, actor=actor or system_actor.SYSTEM_ACTOR, now=at, pending=recorded
        )
        side.merge_pending(pending, recorded)
        if unrecorded:
            closing.pop()
            by_reason[why] -= 1
            if held:
                through_held.pop()
            proposing.append(str(case.id))
            await ctem_case_rescope._propose_close(
                db,
                locked,
                reason=f"{side.held_close_message(unrecorded)}; {ctem_case_rescope.EVIDENCE_LEAD}: no longer holds: {why}",
                resolution=ctem_case_rescope.close_resolution(why),
                now=at,
            )
            continue
        evidence_text = ctem_case_rescope.clip_at_word(
            f"{lead}; threshold {stale_days} days (profile version {version_no}); decided {at.isoformat()}: "
            + "; ".join(lines),
            4000,
        )
        member_reason = f"no longer holds: {why}"
        mine_ids = {str(s.id) for s in mine}
        for member in (m for m in rows if m.external_id in mine_ids):
            member.open = False
            db.add(
                case_events.case_event(
                    locked.id,
                    actor or system_actor.SYSTEM_ACTOR,
                    "issue_closed",
                    at,
                    issue=f"{case_link.SIGNAL_SOURCE}:{member.external_id}",
                    evidence=ctem_case_rescope.EVIDENCE_LEAD,
                    reason=member_reason,
                )
            )
        db.add(
            case_history.transition(
                locked,
                "resolved",
                at,
                reason=member_reason,
                evidence=evidence_text,
                actor=actor or system_actor.SYSTEM_ACTOR,
            )
        )
        # #4300: newer evidence that no longer shows the exposure is a fix, not a re-scope.
        locked.resolution_kind = ctem_case_rescope.close_resolution(why)
        item_result = f"Cancelled: CTEM case {locked.id} closed as not relevant ({why}, #4181)."
        if held:
            # #4381: the person's decision is cancelled with the evidence that made it moot.
            item_result = ctem_case_rescope.clip_at_word(
                f"Cancelled: CTEM case {locked.id} {ctem_case_rescope.SOURCE_CLOSE_LEAD}: {why}, read {at.isoformat()}: "
                + "; ".join(lines),
                1000,
            )
        items, _ = await case_delete.cancel_case_work(
            db,
            locked,
            item_result=item_result,
            timer_outcome=f"cancelled: CTEM case {locked.id} closed as not relevant ({ctem_case_rescope.REASON_CODE})",
            now=at,
            count_decision=True,
        )
        gates_cancelled += len(items)
        await close_cancel.answer_open_evidence_requests(db, locked, now=at)
        # #4308: the released signals and the closed case lose the old day count and threshold too.
        labels_refreshed += ctem_case_rescope._relabel(mine, records, at, stale_days)
        title = ctem_case_rescope.refreshed_title(locked.title)
        if title:
            locked.title = title
            labels_refreshed += 1
        await ctem_case_rescope._release(db, organization_id, mine, at=at, why=why)
        pending.add(
            case_topics.CASE_RESOLVED,
            pending_events.case_data(locked),
            pending_events.event_id_of(case_topics.CASE_RESOLVED, locked, f"rescope:{at.isoformat()}"),
        )
        pending.verticals.add(locked.vertical)
        pending.frame(locked, "state", at)
    if dry_run:
        await db.rollback()
    else:
        await db.flush()
    deferred = len(cases) - read
    next_cursor = str(cases[read - 1].id) if cases and (deferred or more) else None
    out: dict[str, Any] = {
        "dry_run": dry_run,
        "stale_after_days": stale_days,
        "profile_version": version_no,
        "matched": total,
        "cases_read": read,
        "would_close" if dry_run else "closed": len(closing),
        "kept_open": len(kept),
        # #4201: cases that no longer hold but whose gate waits for a person: the close is proposed, never made.
        "would_propose_close" if dry_run else "close_proposed": len(proposing),
        "case_ids_close_proposed": proposing[: ctem_case_rescope.ID_CAP],
        # #4381: of the closes, those made through a gate held by a person on their source's evidence.
        "would_close_through_held_gate" if dry_run else "closed_through_held_gate": len(through_held),
        # #6854: the members closed one by one in cases another member keeps open.
        "would_close_members" if dry_run else "members_closed": members_closed,
        "case_ids_members_closing" if dry_run else "case_ids_members_closed": thinned[: ctem_case_rescope.ID_CAP],
        "by_reason": dict(by_reason),
        "kept_open_by_reason": dict(kept_by_reason),
        "by_path": dict(by_path),
        "case_ids_closing" if dry_run else "case_ids_closed": closing[: ctem_case_rescope.ID_CAP],
        "case_ids_kept_open": kept[: ctem_case_rescope.ID_CAP],
        "deferred": deferred,
        "next_cursor": next_cursor,
        "truncated": next_cursor is not None,
    }
    if not dry_run:
        out["gates_cancelled"] = gates_cancelled
        # #4391: agent-based decisions flagged for a refile with executor options.
        out["decisions_flagged_for_executor"] = refiled
        out["labels_refreshed"] = labels_refreshed
        out["pending"] = pending
    return out


async def daily_blind_spot_pass(
    db: AsyncSession,
    *,
    organization_id: uuid.UUID,
    now: datetime | None = None,
    clock: Any = time.monotonic,
    deadline: float | None = None,
    resume: dict[str, Any] | None = None,
    keep: Callable[[dict[str, Any]], Awaitable[None]] | None = None,
) -> dict[str, Any]:
    """#4216: the ``blind_spot`` re-scope at the end of the daily inventory evaluation, committed page by page.

    A case whose coverage gap is gone resolves ``not_relevant``, through a gate held by a person too when
    the sensor or agent record proves it (#4381); the counts of every page are summed. A failure is logged and answered, never raised into
    the evaluation that called it.

    #6834: past *deadline* (a *clock* value) it stops after the case it is on and answers ``complete`` False.
    *keep* is given the position after each commit (the last case read, the counts so far), *resume* is that
    position. The daily cap and ``pages`` count the cases read, so a page cut in two counts once.
    """
    counts = resume["counts"] if resume else {}
    totals: Counter[str] = Counter(counts.get("totals") or {})
    by_reason: Counter[str] = Counter(counts.get("by_reason") or {})
    kept_by_reason: Counter[str] = Counter(counts.get("kept_open_by_reason") or {})
    cursor: str | None = resume["after"] if resume else None
    try:
        while totals["cases_read"] < ctem_case_rescope.DAILY_PAGES * ctem_case_rescope.PAGE:
            seconds = None if deadline is None else deadline - clock()
            if seconds is not None and seconds <= 0:
                return {**totals, "complete": False}
            out = await rescope(
                db,
                organization_id=organization_id,
                trigger_paths=[member_ends.DAILY_PATH],
                dry_run=False,
                cursor=cursor,
                seconds=seconds,
                reason="daily coverage re-scope",
                clock=clock,
                now=now,
            )
            await db.commit()
            pending = out.pop("pending", None)
            if pending is not None:
                await case_publish.publish_pending(pending)
            for name in (
                "cases_read",
                "closed",
                "kept_open",
                "close_proposed",
                "closed_through_held_gate",
                "members_closed",
                "gates_cancelled",
            ):
                totals[name] += int(out.get(name) or 0)
            by_reason.update(out.get("by_reason") or {})
            kept_by_reason.update(out.get("kept_open_by_reason") or {})
            cursor = out.get("next_cursor")
            if not cursor:
                break
            if keep is not None:
                reached = {"totals": totals, "by_reason": by_reason, "kept_open_by_reason": kept_by_reason}
                await keep({"after": cursor, "counts": reached})
    except Exception:
        logger.warning("CTEM re-scope: the daily blind_spot pass of %s failed", organization_id, exc_info=True)
        try:
            await db.rollback()
        except Exception:
            logger.debug("CTEM re-scope: rollback after the failed pass failed too", exc_info=True)
        return {**totals, "failed": True}
    return {
        **totals,
        "by_reason": dict(by_reason),
        "kept_open_by_reason": dict(kept_by_reason),
        "pages": max(1, -(-totals["cases_read"] // ctem_case_rescope.PAGE)),
        "truncated": bool(cursor),
    }


async def _close_ended_members(
    db: AsyncSession,
    organization_id: uuid.UUID,
    case_id: uuid.UUID,
    ended: list[tuple[CtemSignal, ctem_case_rescope.Verdict]],
    *,
    actor: str,
    at: datetime,
    pending: Any,
) -> int:
    """Close the *ended* members of a case that stays open; how many (#6854).

    The case is locked and its state and open members are read again: one closed or moved since is left alone, and
    so is a case they would leave with no open member (the next pass closes it whole). Each close is one history
    row with the verdict's own reason, its signal is released, and the title follows the devices once. The open
    decisions are neither answered nor cancelled.
    """
    locked = await open_cases.locked_case(db, case_id)
    if locked is None or locked.state not in OPEN_STATES or locked.validation_plan:
        return 0
    current = (await ctem_case_rescope._open_members(db, [case_id])).get(case_id, [])
    held = {m.external_id: m for m in current if m.source == case_link.SIGNAL_SOURCE}
    closing = [(held[str(s.id)], s, v) for s, v in ended if str(s.id) in held]
    if not closing or len(closing) == len(current):
        return 0
    released: dict[str, list[CtemSignal]] = defaultdict(list)
    for member, signal, verdict in closing:
        member.open = False
        if signal.trigger_path != "control_decay":
            # #7319: a control reading keeps its signal on the case: the read that lists its device again reopens it.
            released[verdict.reason].append(signal)
        db.add(
            case_events.case_event(
                case_id,
                actor,
                "issue_closed",
                at,
                issue=f"{case_link.SIGNAL_SOURCE}:{member.external_id}",
                evidence=ctem_case_rescope.clip_at_word(f"{ctem_case_rescope.EVIDENCE_LEAD}: {verdict.evidence}", 1000),
                reason=f"no longer holds: {verdict.reason}",
            )
        )
    for why, signals in released.items():
        await ctem_case_rescope._release(
            db, organization_id, signals, at=at, why=why, lead=ctem_case_rescope.CASE_STAYS_OPEN
        )
    if coverage_case.cause_of_key(getattr(locked, "keys", None) or []) is None:
        await case_title_count.follow_devices(db, locked, now=at)
    else:
        await coverage_cases.settle_coverage_case(db, locked, now=at)
    pending.verticals.add(locked.vertical)
    pending.frame(locked, "issue_closed", at)
    return len(closing)
