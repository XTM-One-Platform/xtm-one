# SPDX-License-Identifier: Apache-2.0

"""Merging cases a person chose."""

from __future__ import annotations

import logging
import uuid
from collections.abc import Iterable, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import String, cast, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ctem_case import CtemCase, CtemCaseEvent, CtemCaseIssue
from app.services.ctem.assets import settled_devices
from app.services.ctem.cases import (
    case_delete,
    case_due,
    case_event_rows,
    case_locks,
    case_severity,
    case_title_count,
    merged_gates,
)
from app.services.ctem.cases import case_owner as ctem_case_owner
from app.services.ctem.cases import cases as rules
from app.services.ctem.cases.case_scoping_origin import mark_merged_scoping, not_affected_cases
from app.services.ctem.core import clock
from app.services.ctem.core.case_tickets import split_listed, unlisted_text, with_unanswered
from app.services.ctem.core.system_actor import SYSTEM_ACTOR
from app.services.ctem.risks import accepted_risks, case_keys
from app.services.ctem.scoping import acceptance_cover
from app.services.ctem.scoping import scope_gate_store as gate_store


def most_urgent(cases: Iterable[CtemCase]) -> str | None:
    """The most urgent severity (P1 first) among *cases*, ``None`` when none holds one (#5690)."""
    held = [c.severity for c in cases if c.severity in case_severity.DEFAULT_SLA_HOURS]
    return min(held, key=case_severity.severity_rank) if held else None


def earliest(values: Iterable[datetime | None]) -> datetime | None:
    """The earliest of *values* in UTC, ``None`` when none is set (#5690)."""
    found = [v for v in (clock.as_utc(x) for x in values) if v is not None]
    return min(found) if found else None


def _take_priority(target: CtemCase, merged: list[CtemCase], *, born: datetime | None = None) -> str | None:
    """#5690: the survivor of a merge takes the most urgent severity and its earliest SLA; never relaxes.

    *merged* leaves out the cases scoped ``proven not affected`` (#6450): their urgency is settled.

    The severity is the most urgent of the survivor and the *merged* cases; the SLA the earliest
    ``sla_due_at`` among the cases holding that severity, the survivor's due date with it unless someone
    chose one (#6869); a survivor with no due date takes the earliest one chosen on a merged case, else its
    SLA. Answers the line the merge's note records, else ``None``.

    *born* is the creation of a split case its emptied source folds into: an SLA that ran out before is
    not taken (#6024), the severity it goes with then gives its default SLA hours from *born*.
    """
    undated = target.due_at is None
    severity = most_urgent([target, *merged])
    changed: list[str] = []
    if severity is not None:
        held = [clock.as_utc(c.sla_due_at) for c in [target, *merged] if c.severity == severity]
        dates = [d for d in held if d is not None]
        sla = earliest(d for d in dates if born is None or d >= born)
        if sla is None and dates and born is not None:
            sla = born + timedelta(hours=case_severity.DEFAULT_SLA_HOURS[severity])
        if case_severity.severity_rank(severity) < case_severity.severity_rank(target.severity):
            changed.append(f"priority {target.severity or 'none'} -> {severity}")
            target.severity = severity
        current = clock.as_utc(target.sla_due_at)
        if sla is not None and (current is None or sla < current):
            changed.append(f"SLA {current.isoformat() if current else 'none'} -> {sla.isoformat()}")
            case_due.move_sla(target, sla)
    if undated and merged:
        chosen = [c for c in merged if case_due.is_chosen(c)]
        due = earliest(c.due_at for c in chosen)
        if due is not None:
            target.due_set_by = next(c.due_set_by for c in chosen if clock.as_utc(c.due_at) == due)
        else:
            due = clock.as_utc(target.sla_due_at) or earliest(c.due_at for c in merged)
        if due is not None:
            changed.append(f"due date none -> {due.isoformat()}")
            target.due_at = due
    return "; ".join(changed) or None


#: #5690: the reason of the note a merge writes when the survivor takes a merged case's priority or dates.
MERGE_PRIORITY_REASON = "taken from the merged cases"


async def scope_cases(
    db: AsyncSession, organization_id: uuid.UUID, vertical: str, *, include_demo: bool = False
) -> list[CtemCase]:
    """The cases of one vertical; a demo case (#3475) only with *include_demo* (the list's filter).

    The recompute, the split, the merge and the counts never see a demo case: it shares
    its source's members and keys, so a source read must never move it.
    """
    query = select(CtemCase).where(CtemCase.organization_id == organization_id, CtemCase.vertical == vertical)
    if not include_demo:
        query = query.where(CtemCase.demo.is_(False))
    return list((await db.execute(query)).scalars())


async def members_by_case(db: AsyncSession, case_ids: list[uuid.UUID]) -> dict[uuid.UUID, list[CtemCaseIssue]]:
    out: dict[uuid.UUID, list[CtemCaseIssue]] = {cid: [] for cid in case_ids}
    if not case_ids:
        return out
    for row in (await db.execute(select(CtemCaseIssue).where(CtemCaseIssue.case_id.in_(case_ids)))).scalars():
        out.setdefault(row.case_id, []).append(row)
    return out


async def gate(db: AsyncSession, row: Any, now: datetime) -> None:
    """Run the scope gate on a source signal; a failure leaves it ``new`` for the on-demand pass (logged)."""

    try:
        async with db.begin_nested():
            # #1953: this pass holds signal row locks: no remote read (#2171).
            await gate_store.evaluate(db, row, now=now, remote_reads=False)
    except Exception:
        logging.getLogger(__name__).warning(
            "CTEM scope gate not run on source signal %s; it stays new", row.id, exc_info=True
        )


#: The note an accepted case's history gets for what the answered decision card did not list (#7282).
NOT_LISTED_NOTE = "not on the decision card the person accepted. It is decided on its own."
#: The devices that note names at most.
NOTED_DEVICES = 10
#: The note the accepted case's history gets for each flaw sent back.
LEFT_NOTE = "not among the flaws accepted on this case. It is decided on its own; the acceptance is unchanged."


#: The result written on a work item of a case a merge folded away (#4379).
MERGED_ITEM_RESULT = (
    "Cancelled: CTEM case {case_id} was merged into {survivor_id}: this item ended with it; "
    "the survivor's own loop decides again."
)


#: The outcome written on a timer of a case a merge folded away (#4379).
MERGED_TIMER_OUTCOME = "cancelled: CTEM case {case_id} merged into {survivor_id}"


async def _open_signals(db: AsyncSession, case_ids: list[uuid.UUID]) -> list[Any]:
    """The signals that are open members of *case_ids*."""
    from app.models.ctem_signal import CtemSignal

    member = select(CtemCaseIssue.id).where(
        CtemCaseIssue.case_id == CtemSignal.case_id,
        CtemCaseIssue.source == "signal",
        CtemCaseIssue.external_id == cast(CtemSignal.id, String),
        CtemCaseIssue.open.is_(True),
    )
    query = select(CtemSignal).where(CtemSignal.case_id.in_(case_ids), member.exists())
    return list((await db.execute(query)).scalars())


def not_listed_note(signal: Any, devices: Sequence[str]) -> str:
    """The history note of a signal sent back because the answered decision card did not list it (#7282). Pure."""
    name = signal.subject_label or signal.subject_ref
    shown = ", ".join(devices[:NOTED_DEVICES])
    more = f" and {len(devices) - NOTED_DEVICES} more" if len(devices) > NOTED_DEVICES else ""
    where = f" on {shown}{more}" if devices and list(devices) != [name] else ""
    return f"{name}{where}: {NOT_LISTED_NOTE}"


async def send_back(
    db: AsyncSession,
    case: CtemCase,
    left: list[Any],
    *,
    now: datetime,
    notes: Mapping[uuid.UUID, str] | None = None,
) -> list[dict[str, Any]]:
    """Take from an accepted *case* the signals *left* outside its entry, each back through the scope gate.

    Answers what each is about: its name and its devices. *notes*: what the history says of a signal, by its id.
    """
    if not left:
        return []
    refs = {f"signal:{s.id}" for s in left} | {i for s in left if (i := accepted_risks.source_issue_of(s))}
    for row in (await members_by_case(db, [case.id]))[case.id]:
        if f"{row.source}:{row.external_id}" in refs:
            await db.delete(row)
    case.pinned_issues = [p for p in case.pinned_issues or [] if p not in refs]
    devices: dict[str, list[str]] = {}
    for signal in left:
        await db.refresh(signal)
        found = settled_devices.named_devices(
            signal.subject_kind, signal.subject_ref, signal.evidence, signal.decision
        ).names
        devices.setdefault(signal.subject_label or signal.subject_ref, []).extend(found)
        signal.case_id, signal.state, signal.updated_at = None, "new", now
        name = signal.subject_label or signal.subject_ref
        ref = f"signal:{signal.id}"
        said = (notes or {}).get(signal.id) or f"{name}: {LEFT_NOTE}"
        db.add(case_event_rows.stamped_event(case.id, SYSTEM_ACTOR, "note", issue=ref, reason=said[:2000], at=now))
    await db.flush()
    for signal in left:
        await gate(db, signal, now)
    return [{"name": name, "devices": sorted(set(found) - {name})} for name, found in sorted(devices.items())]


async def merge_cases(
    db: AsyncSession,
    *,
    organization_id: uuid.UUID,
    vertical: str,
    target_id: uuid.UUID,
    source_ids: Iterable[uuid.UUID],
    actor: str,
    reason: str | None = None,
    now: datetime | None = None,
    audit_user: Any = None,
    actor_kind: str = "system",
    not_covered: list[dict[str, Any]] | None = None,
    born: datetime | None = None,
) -> CtemCase:
    """Merge cases into *target_id* (``dev-docs/ctem-cases.md`` section 5, manual merge).

    *audit_user*, the person the merge is made for (a ``User``), gets one audit row per
    merged-away case (#2880): its id, title, path, the survivor, the actor and the reason.

    #4379: each merged-away case's work ends with it (:func:`_cancel_merged_work`): its open
    items (decision cards included), the items waiting on them and its armed timers are
    cancelled with a result naming the survivor, whose own loop decides again. *actor_kind*
    ``user`` (a person's merge) cancels an item a run holds too; an agent's or the loop's
    merge leaves a held item to its run.

    #7441: a gate a merged case was waiting on ends with its card, as ``cancelled``, so the survivor never waits on a
    decision that no longer exists (:mod:`merged_gates`). The survivor's own wait stays, and so does one whose card
    is still open. A survivor left in ``waiting_decision`` with no open decision goes back to ``analyzing``.

    #5690: the survivor takes the most urgent severity of itself and the merged cases with the earliest
    SLA of that severity, its due date with it unless someone chose one (:func:`_take_priority`); never
    relaxes. *born* is given when the survivor is a split case taking its emptied source. One ``note`` event records what it took. #6450: a merged case
    whose scoping verdict is ``proven not affected`` gives none of them, and the scoping events of every
    merged case are marked with their case, so the survivor's own verdict stays the current one
    (``ctem_case_scoping_origin``).

    The surviving case keeps its state, owner and chosen due date; it takes every key,
    pinned issue, member and history event of the merged cases, so a recompute
    maps all of their keys to it. The merged cases are removed; the survivor
    records one ``merge`` event per merged case (its id as ``from``, its keys as
    ``to``). Raises :class:`ctem_cases.CaseRuleError` when the target is among
    the sources, a case is unknown in this organization and vertical, or
    nothing is left to merge.

    #7243: the survivor and the merged cases are locked, then read (``case_locks.locked_cases``), so two merges that
    share a case run one after the other and the second adds to what the first committed. A merged case another
    merge took meanwhile is unknown. A wait past ``case_locks.CASE_LOCK_TIMEOUT`` raises a lock wait
    (``case_locks.is_lock_wait``) with nothing changed: the tool and the API answer busy, a sweep retries its fold.

    #7250: the survivor takes the tickets of the merged cases and keeps every one that is not finished, however many
    (``ctem/core/case_tickets.py``), with the ticket creations nobody knows the outcome of.

    #6726, #6744: a target accepted as a risk takes the merged cases, and what its ledger entry does not cover goes
    back through the scope gate (:func:`_send_back`); *not_covered* receives the name and devices of each. A merged
    case the entry does not cover whole gives it no priority. The entry of a merged case that was accepted stays in
    force with no case.
    """
    now = now or datetime.now(UTC)
    wanted = list(dict.fromkeys(source_ids))
    if target_id in wanted:
        raise rules.CaseRuleError("the surviving case cannot also be merged into itself")
    if not wanted:
        raise rules.CaseRuleError("a merge needs at least one other case")
    cases = await case_locks.locked_cases(db, [target_id, *wanted], organization_id=organization_id, vertical=vertical)
    unknown = [str(c) for c in [target_id, *wanted] if c not in cases]
    if unknown:
        raise rules.CaseRuleError(f"not a case of this organization: {', '.join(unknown[:5])}")
    target = cases[target_id]
    # #5690: read before the merged cases are removed: a merged P1 and its SLA are never dropped.
    settled = await not_affected_cases(db, wanted)
    leaving: list[Any] = []
    if target.state == "accepted_risk":
        brought = await _open_signals(db, wanted)
        leaving = [s for s in brought if not await acceptance_cover.takes(db, target, s, now=now)]
        # #6726: only a case the acceptance covers whole gives it a priority.
        settled = {*settled, *(set(wanted) - {s.case_id for s in brought}), *(s.case_id for s in leaving)}
    taken = _take_priority(target, [cases[s] for s in wanted if s not in settled], born=clock.as_utc(born))
    if taken:
        db.add(
            case_event_rows.stamped_event(
                target_id, actor, "note", reason=f"Priority {MERGE_PRIORITY_REASON}: {taken}", at=now
            )
        )
    await mark_merged_scoping(db, wanted)
    # #7441: read before the merged cases' events join the survivor's, which would hide whose wait is whose.
    waited = await merged_gates.read(db, target_id, wanted)

    # #5460: the survivor's own owner event, read before the merged cases' events join its history.
    kept_owner = await ctem_case_owner.newest_owner_event(db, target_id)
    members = await members_by_case(db, [target_id, *wanted])
    held = {f"{r.source}:{r.external_id}" for r in members[target_id]}
    keys = list(target.keys or [])
    pinned = list(target.pinned_issues or [])
    tickets = [dict(t) for t in (target.tickets or []) if isinstance(t, dict)]
    brought_tickets: list[Any] = []
    merges: list[CtemCaseEvent] = []
    for source_id in wanted:
        source = cases[source_id]
        for key in source.keys or []:
            if key not in keys:
                keys.append(key)
        # The merged case's tickets move to the survivor with their sync records (#3112): the sync keeps them.
        held_tickets = {(t.get("integration"), t.get("key")) for t in tickets if t.get("key")}
        brought_tickets += source.tickets or []
        for ticket in source.tickets or []:
            if not isinstance(ticket, dict) or not ticket.get("key"):
                continue
            if (ticket.get("integration"), ticket.get("key")) not in held_tickets:
                tickets.append(dict(ticket))
        for member_id in source.pinned_issues or []:
            if member_id not in pinned:
                pinned.append(member_id)
        for row in members[source_id]:
            member_id = f"{row.source}:{row.external_id}"
            if member_id not in held:
                held.add(member_id)
                db.add(CtemCaseIssue(case_id=target_id, source=row.source, external_id=row.external_id, open=row.open))
            await db.delete(row)
        # The merged case's history moves to the survivor: nothing of it is lost.
        await db.execute(update(CtemCaseEvent).where(CtemCaseEvent.case_id == source_id).values(case_id=target_id))
        # So do the signals that opened or joined it (#1529): a signal never outlives its case.
        from app.models.ctem_signal import CtemSignal

        await db.execute(update(CtemSignal).where(CtemSignal.case_id == source_id).values(case_id=target_id))
        merges.append(
            case_event_rows.stamped_event(
                target_id,
                actor,
                "merge",
                from_value=str(source_id),
                to_value=(", ".join(source.keys or []) or source.title)[:300],
                reason=reason,
                at=now,
            )
        )
        db.add(merges[-1])
        if audit_user is not None:
            from app.services.audit import log_audit

            await log_audit(
                db,
                user=audit_user,
                action="merge",
                entity_type="ctem_case",
                entity_id=source_id,
                entity_name=source.title[:255] if source.title else None,
                summary=f"Merged CTEM case {source.title!r} into {target_id}",
                details={
                    "into": str(target_id),
                    "actor": actor,
                    "reason": reason,
                    "trigger_path": source.trigger_path,
                    "merged_at": now.isoformat(),
                },
            )
        await cancel_merged_work(db, source, target, now=now, keep_held=actor_kind != "user")
        await db.delete(source)
    target.keys = keys
    target.pinned_issues = pinned
    # #7250: no ticket that is not finished leaves the list, and the last merge event names the finished ones that do.
    target.tickets, gone = split_listed(with_unanswered(tickets, brought_tickets))
    merges[-1].evidence = unlisted_text(gone)
    await db.flush()
    await merged_gates.end_merged_waits(db, target, waited, now=now)
    # #6744: an accepted case takes no flaw or device its entry does not cover: the gate decides it on its own.
    left = await send_back(db, target, leaving, now=now)
    if not_covered is not None:
        not_covered.extend(left)
    # #5460: the moved owner events keep their time, so the newest one may be a merged case's: the survivor
    # re-states its own basis (recomputed over the union when the routing gave the owner), owner unchanged.
    restated = await ctem_case_owner.merged_owner_event(db, target, kept_owner, now=now)
    if restated is not None:
        db.add(restated)
    # #5640: a patch survivor's title names every CVE and the device count it now holds; open decisions follow.
    # #6683: any other title that ends with a device count follows it.

    await case_title_count.follow_devices(db, target, now=now)
    return target


def _merged_view(source: Any, target: Any) -> Any:
    """*source* as the work cleanup reads it: its id, and only the simulations *target* does not record (#4379).

    A simulation both cases record names the survivor's work too: its items stay.
    """
    from types import SimpleNamespace

    kept = set(case_delete.case_simulations(target))
    own = [{"ref": sim} for sim in case_delete.case_simulations(source) if sim not in kept]
    return SimpleNamespace(id=source.id, demo=getattr(source, "demo", False), validations=own, attack_path=None)


def _moment(at: datetime) -> str:
    at = at.astimezone(UTC)
    return f"{at.day} {at:%b %Y} at {at:%H:%M} UTC"


def dropped_reminder_note(due: datetime, kept: datetime) -> str:
    """The History note of a reminder a merge cancels because the survivor has its own (#7319, pure).

    The History row shows the first sentence alone, cut at its width: it leads with the cancellation. No id, no key.
    """
    return (
        f"The merge cancelled a reminder due on {_moment(due)}. "
        f"This case keeps its own reminder, due on {_moment(kept)}."
    )


def reminders_note(due: Sequence[datetime]) -> str:
    """The History note of the reminders a merge keeps, one date per reminder (pure); a person reads it: no id, no key."""
    moments = sorted({at.astimezone(UTC).replace(second=0, microsecond=0) for at in due})
    *first, last = [_moment(at) for at in moments]
    dates = f"{', '.join(first)} and {last}" if first else last
    if len(due) == 1:
        return f"A reminder set on a merged case now belongs to this case. It is due on {dates}."
    return f"{len(due)} reminders set on a merged case now belong to this case. They are due on {dates}."


async def cancel_merged_work(
    db: AsyncSession, source: Any, target: Any, *, now: datetime, keep_held: bool
) -> tuple[list[Any], list[Any]]:
    """Cancel the open items and armed timers of *source*, merged into *target* (#4379); answers both lists.

    No decision is counted: a merge is not a close. #5672: a card waiting for a person that names
    *source* in its payload only (a PIR desk draft card: the draft lives in OpenCTI) is handed to
    *target* instead, kept open, so a merge never strands it.
    """
    from app.services.work_item_case_decision_fold import PLATFORM_CANCEL_KEY, UPGRADE_REPAIR_VERSION

    names = {"case_id": source.id, "survivor_id": target.id}
    reminders: list[Any] = []
    if case_keys.follows_sensors(source) and case_keys.follows_sensors(target):
        # #7319: a reminder about a device of the merged case is kept: the survivor follows the device now.
        # One the survivor already has its own of ends with the merge: the History says its date.
        reminders, dropped = await case_delete.hand_timers(db, source, target.id)
        notes = [reminders_note([t.due_at for t in reminders])] if reminders else []
        for said in [*notes, *(dropped_reminder_note(due, kept) for due, kept in dropped)]:
            db.add(case_event_rows.stamped_event(target.id, SYSTEM_ACTOR, "note", reason=said[:2000], at=now))
    items, timers = await case_delete.cancel_case_work(
        db,
        _merged_view(source, target),
        item_result=MERGED_ITEM_RESULT.format(**names),
        timer_outcome=MERGED_TIMER_OUTCOME.format(**names),
        now=now,
        keep_held=keep_held,
        survivor_id=target.id,
    )
    ended = {item.id for item in items}
    for timer in reminders:
        if timer.unless_work_item_id in ended:
            timer.unless_work_item_id = None  # the merge ended that item, not the work it stood for
    # #5572: a merge is the platform's cancel, never a person's (#4312): the card is not read as a hold.
    for item in items:
        payload = dict(getattr(item, "payload", None) or {})
        payload.setdefault(PLATFORM_CANCEL_KEY, UPGRADE_REPAIR_VERSION)
        item.payload = payload
    return items, timers
