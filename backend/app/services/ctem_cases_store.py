# SPDX-License-Identifier: Apache-2.0

"""CTEM Cases persistence: merge a recompute, change a case, read cases (#11545).

The rules are in ``services/ctem_cases.py`` (pure); this module writes what
they decide and records every change as a ``ctem_case_events`` row. Recompute
writes membership and the system transitions only; state, owner, due date and
notes are written by :func:`update_case` alone.

Cases are shared by the organization and hold ids and workflow only (#11613):
no name, CVE, score, asset, priority or count is stored. What a viewer sees of
them is decided at read time by ``services/ctem_cases_view.py`` from the
viewer's own source read. A recompute MERGES one user's view: it adds and
reopens what that user sees open and resolves only what that user's read
confirmed closed, so a narrower view never closes or shrinks a case.
"""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from sqlalchemy import String, and_, cast, func, or_, select, text, tuple_, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.models.ctem_case import CLOSED_STATES, OPEN_STATES, CtemCase, CtemCaseEvent, CtemCaseIssue
from app.services import ctem_case_due as case_due
from app.services import ctem_case_version_history as version_history
from app.services import ctem_case_versions
from app.services import ctem_cases as rules
from app.services.ctem.assets.source_issue import SourceIssue
from app.services.ctem.core import check_results
from app.services.ctem.core.case_tickets import split_listed, unlisted_text, with_unanswered
from app.services.ctem.core.system_actor import SYSTEM_ACTOR
from app.services.ctem.signals.case_link import SIGNAL_HELD
from app.services.ctem_case_scoping_origin import mark_merged_scoping, not_affected_cases
from app.services.ctem_fixed_version import fold_by_platform

if TYPE_CHECKING:
    from app.services.ctem_accepted_risks import Acceptance
    from app.services.ctem_case_loop import PendingEvents
    from app.services.ctem_case_split_inherit import Inheritance

logger = logging.getLogger(__name__)

#: Most cases one list page returns.
MAX_PAGE = 200

#: The scope gate severity a reader case takes from its priority (dev-docs/ctem-cases.md section 4.3).
PRIORITY_SEVERITY: dict[str, str] = {"critical": "P1", "high": "P2", "medium": "P3", "low": "P3"}
#: The case event that records a case was announced to the loop (``ctem_case.opened`` raised).
ANNOUNCED = "announced"


def announce(
    db: AsyncSession, case: CtemCase, events: PendingEvents | None, at: datetime, *, reason: str | None = None
) -> None:
    """Queue ``ctem_case.opened`` for *case* and record it with an ``announced`` event, so it is raised once.

    Nothing is written without *events*: the scheduled backfill
    (``ctem_case_loop.announce_unannounced``) announces the case later.
    """
    if events is None:
        return
    from app.services import ctem_case_loop as loop

    db.add(_event(case.id, SYSTEM_ACTOR, ANNOUNCED, to_value=loop.CASE_OPENED, reason=reason, at=at))
    events.verticals.add(case.vertical)
    events.frame(case, "created", at)
    # The event is dated at the case's creation, whenever it is raised (the backfill runs hourly).
    events.add(loop.CASE_OPENED, loop.opened_data(case), loop.case_event_id(loop.CASE_OPENED, case, "open"))


def _state_event(case: CtemCase, events: PendingEvents | None, at: datetime) -> None:
    """Queue ``ctem_case.resolved`` or ``ctem_case.reopened`` for a state the recompute just wrote."""
    if events is None:
        return
    from app.services import ctem_case_loop as loop

    name = loop.CASE_RESOLVED if case.state == "resolved" else loop.CASE_REOPENED
    events.verticals.add(case.vertical)
    events.frame(case, "state", at)
    events.add(name, loop.case_data(case), loop.case_event_id(name, case, at.isoformat()))


def _rank(case: CtemCase, members: list[SourceIssue], now: datetime) -> bool:
    """Give an open reader case the severity and SLA of its priority; a more urgent read escalates, never relaxes.

    *members* are the open issues of the case this read sees. True when the
    severity changed.
    """
    from app.services import ctem_case_loop as loop

    if not members or case.state not in OPEN_STATES:
        return False
    severity = PRIORITY_SEVERITY[rules.default_priority(members)]
    current = case.severity
    if current in loop.DEFAULT_SLA_HOURS and loop.severity_rank(current) <= loop.severity_rank(severity):
        return False
    case.severity = severity
    due = now + timedelta(hours=loop.DEFAULT_SLA_HOURS[severity])
    sla = rules.as_utc(case.sla_due_at)
    if sla is None or sla > due:
        case_due.move_sla(case, due)
    return True


def _rerank(case: CtemCase, members: list[SourceIssue], now: datetime) -> bool:
    """Recompute an open reader case's severity from *members* alone, after issues left it (#2047).

    Unlike :func:`_rank`, it may relax: the issues that drove the old severity are fixed below every
    running version. A severity the loop set from a decision record (no source member left) is kept.
    """
    if not members or case.state not in OPEN_STATES:
        return False
    severity = PRIORITY_SEVERITY[rules.default_priority(members)]
    if case.severity == severity:
        return False
    from app.services import ctem_case_loop as loop

    case.severity = severity
    case_due.move_sla(case, now + timedelta(hours=loop.DEFAULT_SLA_HOURS[severity]))
    return True


def _reprioritize(
    db: AsyncSession,
    case: CtemCase,
    rule: Callable[[CtemCase, list[SourceIssue], datetime], bool],
    members: list[SourceIssue],
    now: datetime,
) -> None:
    """Apply *rule* (:func:`_rank` or :func:`_rerank`) and record the SLA it moved in the history (#6869)."""
    before = case_due.urgency_of(case)
    rule(case, members, now)
    if (moved := case_due.moved_event(case, before, now)) is not None:
        db.add(moved)


def _most_urgent(cases: Iterable[CtemCase]) -> str | None:
    """The most urgent severity (P1 first) among *cases*, ``None`` when none holds one (#5690)."""
    from app.services import ctem_case_loop as loop

    held = [c.severity for c in cases if c.severity in loop.DEFAULT_SLA_HOURS]
    return min(held, key=loop.severity_rank) if held else None


def _earliest(values: Iterable[datetime | None]) -> datetime | None:
    """The earliest of *values* in UTC, ``None`` when none is set (#5690)."""
    found = [v for v in (rules.as_utc(x) for x in values) if v is not None]
    return min(found) if found else None


def _split_due(origins: Iterable[CtemCase], at: datetime) -> CtemCase | None:
    """The origin whose due date a split takes: the earliest still ahead at *at* that is not just its SLA (#6869)."""
    dated = [
        (due, c)
        for c in origins
        if (due := rules.as_utc(c.due_at)) is not None
        and due >= at
        and (case_due.is_chosen(c) or due != rules.as_utc(c.sla_due_at))
    ]
    return min(dated, key=lambda pair: pair[0])[1] if dated else None


def _split_priority(
    origins: list[CtemCase], moved: list[str], issues: Mapping[str, SourceIssue] | None, now: datetime
) -> tuple[str | None, datetime | None, datetime | None]:
    """#5690: the severity, SLA and due date of a case a manual split creates.

    The priority of the *moved* members when the splitter's read holds them (``rules.default_priority``),
    else the most urgent severity of the *origins*. The SLA is the earliest origin SLA of that severity,
    else ``now`` plus the severity's default SLA hours; the due date the one chosen on an origin
    (:func:`_split_due`), else that SLA. Nothing when neither the members nor the origins give a severity.

    #6024: a case is never born overdue on a date before its creation: an origin due date or SLA already
    past at *now* is not copied, and the case takes ``now`` plus the severity's default SLA hours.
    """
    from app.services import ctem_case_loop as loop

    read = [issues[m] for m in moved if issues and m in issues]
    severity = PRIORITY_SEVERITY[rules.default_priority(read)] if read else _most_urgent(origins)
    if severity is None:
        return None, None, None
    own = now + timedelta(hours=loop.DEFAULT_SLA_HOURS[severity])
    at = rules.as_utc(now) or now
    held = (rules.as_utc(c.sla_due_at) for c in origins if c.severity == severity)
    sla = _earliest(d for d in held if d is not None and d >= at) or own
    dated = _split_due(origins, at)
    return severity, sla, rules.as_utc(dated.due_at) if dated is not None else sla


def _split_trigger_path(signals: Iterable[Any], origins: Iterable[CtemCase]) -> str:
    """#6024: the trigger path of a case a manual split creates, read from what it takes.

    The path of the earliest moved signal (by ``first_seen_at``, the one that opened the subject);
    with no moved signal naming one, the path the *origins* agree on; else ``new_vulnerability``, the
    path of a reader case. Never the column default whatever the moved signals are. Pure.
    """
    floor = datetime.max.replace(tzinfo=UTC)
    named = [s for s in signals if str(getattr(s, "trigger_path", "") or "").strip()]
    if named:
        first = min(named, key=lambda s: rules.as_utc(getattr(s, "first_seen_at", None)) or floor)
        return str(first.trigger_path).strip()[:30]
    paths = {str(c.trigger_path).strip() for c in origins if str(getattr(c, "trigger_path", "") or "").strip()}
    return paths.pop()[:30] if len(paths) == 1 else "new_vulnerability"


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
    from app.services import ctem_case_loop as loop

    undated = target.due_at is None
    severity = _most_urgent([target, *merged])
    changed: list[str] = []
    if severity is not None:
        held = [rules.as_utc(c.sla_due_at) for c in [target, *merged] if c.severity == severity]
        dates = [d for d in held if d is not None]
        sla = _earliest(d for d in dates if born is None or d >= born)
        if sla is None and dates and born is not None:
            sla = born + timedelta(hours=loop.DEFAULT_SLA_HOURS[severity])
        if loop.severity_rank(severity) < loop.severity_rank(target.severity):
            changed.append(f"priority {target.severity or 'none'} -> {severity}")
            target.severity = severity
        current = rules.as_utc(target.sla_due_at)
        if sla is not None and (current is None or sla < current):
            changed.append(f"SLA {current.isoformat() if current else 'none'} -> {sla.isoformat()}")
            case_due.move_sla(target, sla)
    if undated and merged:
        chosen = [c for c in merged if case_due.is_chosen(c)]
        due = _earliest(c.due_at for c in chosen)
        if due is not None:
            target.due_set_by = next(c.due_set_by for c in chosen if rules.as_utc(c.due_at) == due)
        else:
            due = rules.as_utc(target.sla_due_at) or _earliest(c.due_at for c in merged)
        if due is not None:
            changed.append(f"due date none -> {due.isoformat()}")
            target.due_at = due
    return "; ".join(changed) or None


#: #5690: the reason of the note a merge writes when the survivor takes a merged case's priority or dates.
MERGE_PRIORITY_REASON = "taken from the merged cases (#5690)"


def _event(case_id: uuid.UUID, actor: str, kind: str, **kw: Any) -> CtemCaseEvent:
    return CtemCaseEvent(case_id=case_id, actor=actor, kind=kind, at=kw.pop("at", None) or datetime.now(UTC), **kw)


def _split_member(member_id: str) -> tuple[str, str]:
    source, _, external_id = member_id.partition(":")
    return source, external_id


async def _scope_cases(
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


async def _members(db: AsyncSession, case_ids: list[uuid.UUID]) -> dict[uuid.UUID, list[CtemCaseIssue]]:
    out: dict[uuid.UUID, list[CtemCaseIssue]] = {cid: [] for cid in case_ids}
    if not case_ids:
        return out
    for row in (await db.execute(select(CtemCaseIssue).where(CtemCaseIssue.case_id.in_(case_ids)))).scalars():
        out.setdefault(row.case_id, []).append(row)
    return out


async def member_ids(db: AsyncSession, *, organization_id: uuid.UUID, vertical: str) -> list[str]:
    """Every member id of the organization's cases (what a source read looks up by id).

    One query of the two member columns (#4152): the read loaded every case of the vertical whole
    (its JSON columns included) and then every member row, 0.2 to 3.1 s on ctem.one (1,939 members).
    A demo case is left out, as :func:`_scope_cases` leaves it out.
    """
    query = (
        select(CtemCaseIssue.source, CtemCaseIssue.external_id)
        .join(CtemCase, CtemCase.id == CtemCaseIssue.case_id)
        .where(
            CtemCase.organization_id == organization_id,
            CtemCase.vertical == vertical,
            CtemCase.demo.is_(False),
        )
        .distinct()
    )
    return sorted({f"{source}:{external_id}" for source, external_id in (await db.execute(query)).all()})


async def member_cases(db: AsyncSession, *, organization_id: uuid.UUID, vertical: str) -> dict[str, tuple[str, ...]]:
    """The case ids of each member of :func:`member_ids` (#6596): the scope an ambiguous asset name is settled in."""
    query = (
        select(CtemCaseIssue.source, CtemCaseIssue.external_id, CtemCaseIssue.case_id)
        .join(CtemCase, CtemCase.id == CtemCaseIssue.case_id)
        .where(
            CtemCase.organization_id == organization_id,
            CtemCase.vertical == vertical,
            CtemCase.demo.is_(False),
        )
    )
    found: dict[str, list[str]] = {}
    for source, external_id, case_id in (await db.execute(query)).all():
        found.setdefault(f"{source}:{external_id}", []).append(str(case_id))
    return {member: tuple(sorted(cases)) for member, cases in found.items()}


async def apply_recompute(
    db: AsyncSession,
    *,
    organization_id: uuid.UUID,
    vertical: str,
    issues: Iterable[SourceIssue],
    closed: Iterable[str] = (),
    actor: str = SYSTEM_ACTOR,
    events: PendingEvents | None = None,
    now: datetime | None = None,
    checkpoint: Callable[[], Awaitable[None]] | None = None,
) -> dict[str, int]:
    """Merge one user's view into the shared cases of one vertical.

    *checkpoint* (#4592), when given, is awaited after each case's write: the caller commits there,
    so a case row is locked for its own write only, never for the whole pass (an agent's write of a
    case the pass already wrote, or has not reached, no longer waits minutes and answers Busy).

    *issues* are the open issues that user sees, *closed* the member ids their
    read confirmed closed. Answers the counts written: created, updated,
    resolved, reopened, signals, no_known_fix (counts of this user's own view only).

    The recompute never builds a case (#1529): an issue whose fix no case
    holds is recorded as a signal (``ctem_source_signals``) and its case opens
    through the scope gate and ``ctem_case_loop.open_from_signal`` only; an
    issue joining an existing case records its signal too, joined to that case.
    ``created`` counts the cases those signals opened in this pass.

    *events* collects the case events (``ctem_case.opened`` on a new case,
    ``reopened`` and ``resolved`` on a state the read moved) for the caller to
    publish after its commit (``ctem_case_loop.publish_pending``); a recompute
    that changes nothing collects none. An open case takes the severity and SLA
    of the priority of the issues this read sees (:func:`_rank`).
    """
    now = now or datetime.now(UTC)
    issues = list(issues)
    # A member the declared version puts outside every affected range is closed with that reason (CTEM-11).
    not_affected = {i.member_id: i.not_affected for i in issues if i.not_affected}
    closed = list(dict.fromkeys([*closed, *not_affected]))
    cases = await _scope_cases(db, organization_id, vertical)
    members = await _members(db, [c.id for c in cases])
    by_id = {str(c.id): c for c in cases}
    # An upgrade case the asset inventory shows fixed on every asset leaves the case scope (#1252): an open
    # one resolves, a resolved one is not reopened by issues still open at source on a version nobody runs.
    # One inventory read per upgrade case: it decides #1252 and records the per-device history (#1694).
    history = await _recompute_history(db, cases)
    fixed_in_inventory: set[uuid.UUID] = set()
    # #2047: every version each upgrade case's product runs, so an issue fixed below all of them leaves the case.
    running_of: dict[uuid.UUID, tuple[str, ...] | None] = {}
    for c in cases:
        running = await ctem_case_versions.for_case(db, c, with_devices=True)
        # A patch case's versions are named per product (#3885): never compared with one issue's fix.
        running_of[c.id] = (
            ctem_case_versions.every_running_version(running) if c.remediation_kind == "upgrade" else None
        )
        if await version_history.record(db, c, running, history.get(c.id, []), at=now) and checkpoint:
            await checkpoint()  # its versions event inserted: the case row is held until this commit
        # A patch case is fixed in the inventory once every asset runs its product's fix or later (#3885).
        known_fix = bool(c.fixed_version) or bool(ctem_case_versions.patch_products(c))
        if (
            # #6841: an accepted patch case is proven by the unaffected pass, which dates each device's reading.
            (c.state in (*OPEN_STATES, "resolved") or (c.state == "accepted_risk" and c.remediation_kind == "upgrade"))
            and known_fix
            and running is not None
            and ctem_case_versions.all_on_fixed(running)
            # #5928: a patch case also needs every member row checked and every named product compared.
            and (c.remediation_kind != "patch" or await ctem_case_versions.patch_fixed_in_inventory(db, c, running))
        ):
            fixed_in_inventory.add(c.id)
    # A resolved case closed by a decision holds while its issues stay as they were (#1646).
    decided = _decided_closures({c.id: history.get(c.id, []) for c in cases if c.state == "resolved"})
    from app.services import ctem_accepted_risks as ledger

    flaws = {
        e.case_id: ledger.flaws_of(e) for e in await ledger.entries_in_force(db, organization_id, vertical, now=now)
    }
    snapshots = [
        rules.CaseSnapshot(
            id=str(c.id),
            keys=list(c.keys or []),
            state=c.state,
            pinned_issues=list(c.pinned_issues or []),
            # A signal member is not a source issue: recompute never adds, reopens or closes it.
            members={f"{r.source}:{r.external_id}": r.open for r in members[c.id] if r.source != "signal"},
            validation_plan=bool(getattr(c, "validation_plan", False)),
            fixed_in_inventory=c.id in fixed_in_inventory,
            decided_closure=decided.get(c.id),
            running_versions=running_of.get(c.id),
            accepted=_accepted_flaws(c, members[c.id], flaws),
        )
        for c in cases
    ]
    counts = {"created": 0, "updated": 0, "resolved": 0, "reopened": 0, "signals": 0}
    seen = {i.member_id: i for i in issues if not i.not_affected}
    opened: set[uuid.UUID] = set()
    joined: dict[uuid.UUID, set[str]] = {}
    plans = rules.plan_recompute(snapshots, issues, closed)
    # #6726: a flaw an acceptance does not cover leaves it before its own case is looked for.
    kept: set[str] = set()
    room = LEAVE_MAX
    for plan in plans:
        if not plan.leave or plan.case_id is None:
            continue
        case = by_id[plan.case_id]
        left, waiting = await _leave_acceptance(
            db,
            case,
            members[case.id],
            {m: seen[m] for m in plan.leave if m in seen},
            room=room,
            now=now,
            checkpoint=checkpoint,
        )
        room -= left
        kept |= waiting
    for plan in plans:
        if kept and plan.case_id is not None:
            plan.add = [m for m in plan.add if m not in kept]
            plan.reopen = [m for m in plan.reopen if m not in kept]
        if plan.case_id is None:
            # A fix no case holds yet: each issue is a signal; the gate decides whether a case opens (#1529).
            remediation = plan.remediation
            if remediation is None:  # a new-case plan always carries its remediation
                continue
            for member_id in plan.add:
                issue = seen.get(member_id)
                if issue is None or member_id in kept:
                    continue
                signal, created = await _source_signal(db, organization_id, issue, remediation, now)
                # Hand the loop back between signals: a read of hundreds of new issues never holds it in one go.
                await asyncio.sleep(0)
                if signal is None:
                    continue
                counts["signals"] += int(created)
                case = await _case_of_signal(db, signal, vertical=vertical, events=events, now=now)
                if case is None:
                    continue
                if case.id not in by_id and case.id not in opened:
                    opened.add(case.id)
                    counts["created"] += 1
                # The case takes the severity of the most urgent issue this read sees; never relaxes.
                _reprioritize(db, case, _rank, [issue], now)
                done = joined.setdefault(case.id, {f"{r.source}:{r.external_id}" for r in members.get(case.id, [])})
                if member_id not in done:
                    done.add(member_id)
                    source, external_id = _split_member(member_id)
                    db.add(CtemCaseIssue(case_id=case.id, source=source, external_id=external_id, open=True))
                    db.add(_event(case.id, actor, "issue_added", issue=member_id, at=now))
                if checkpoint:
                    await checkpoint()
            continue
        case = by_id[plan.case_id]
        planned_from = case.state
        if checkpoint:
            # Committed per case (#4592): an agent may have written this case since the pass read it. Its row is
            # locked and re-read now, and a state the plan read is no longer the case's is left to that write.
            await db.refresh(case, with_for_update=True)
        rows = {f"{r.source}:{r.external_id}": r for r in members[case.id]}
        if plan.add_keys:
            # The folded upgrade target moved: the case keeps its members and takes the new key (CTEM-11).
            case.keys = [*(case.keys or []), *(k for k in plan.add_keys if k not in (case.keys or []))]
            if plan.remediation is not None:
                held = case.fixed_version
                case.title = plan.remediation.title
                case.fixed_version = plan.remediation.fixed_version
                case.fixed_versions = dict(plan.remediation.fixed_versions)
                if case.fixed_version and case.fixed_version != held:
                    # Its open decisions were filed for the old target: each says so and is marked stale (#3484).
                    from app.services.ctem_case_loop import queue_retargeted
                    from app.services.ctem_decision_retarget import flag_open_decisions

                    flagged = await flag_open_decisions(db, case, old=held, new=case.fixed_version, now=now)
                    # The flag asks for a refile; the event starts the case's run that does it (#3882).
                    queue_retargeted(events, case, old=held, new=case.fixed_version, flagged=flagged)
            for key in plan.add_keys:
                db.add(_event(case.id, actor, "retargeted", to_value=key, at=now))
        for member_id in plan.add:
            source, external_id = _split_member(member_id)
            db.add(CtemCaseIssue(case_id=case.id, source=source, external_id=external_id, open=True))
            db.add(_event(case.id, actor, "issue_added", issue=member_id, at=now))
        # Every issue of the case this read sees is a signal too, joined to the case that holds its fix
        # (#1529); a re-read moves the signal's last sighting, never adds one.
        platform_maps: list[dict[str, str]] = []
        for member_id in sorted({*plan.add, *plan.reopen, *(m for m, r in rows.items() if r.open)}):
            fix = rules.remediation_of(seen[member_id]) if member_id in seen else None
            if fix is None:
                continue
            # A CVE case fixed per release line keeps its per-product lines (#3954), never a platform map.
            lined = any(isinstance(v, list) for v in (case.fixed_versions or {}).values())
            if not lined and fix.key in (case.keys or []) and fix.fixed_version == case.fixed_version:
                platform_maps.append(dict(fix.fixed_versions))
            signal, created = await _source_signal(db, organization_id, seen[member_id], fix, now)
            counts["signals"] += int(created)
            if signal is not None:
                from app.services import ctem_case_loop as loop

                await loop.join_case(db, signal, case, events=events, now=now)
        if platform_maps:
            # The fix of each platform follows what the members' source names now (#1572).
            platforms = fold_by_platform(platform_maps)
            if platforms != dict(case.fixed_versions or {}):
                case.fixed_versions = platforms
        for member_id in plan.reopen:
            rows[member_id].open = True
            db.add(_event(case.id, actor, "issue_reopened", issue=member_id, at=now))
        settled = set(plan.settled)
        for member_id in plan.resolve:
            rows[member_id].open = False
            evidence = not_affected.get(member_id) or (
                rules.FIXED_BELOW_RUNNING if member_id in settled else rules.CLOSED_AT_SOURCE
            )
            db.add(_event(case.id, actor, "issue_closed", issue=member_id, evidence=evidence, at=now))
        if plan.add or plan.reopen or plan.resolve or plan.add_keys:
            counts["updated"] += 1
        if (
            plan.new_state
            and case.state == planned_from
            and not await _keeps_acceptance(db, case, plan, now=now, events=events)
        ):
            db.add(
                _event(
                    case.id,
                    SYSTEM_ACTOR,
                    "state",
                    from_value=case.state,
                    to_value=plan.new_state,
                    reason=plan.reason,
                    evidence=plan.evidence,
                    at=now,
                )
            )
            counts["resolved" if plan.new_state == "resolved" else "reopened"] += 1
            if plan.new_state == "resolved":
                # Every close says how (#3979): ctem_case.resolved carries it and subscribers filter on it.
                fixed = plan.evidence in (rules.FIXED_IN_INVENTORY, rules.ALL_FIXED_BELOW_RUNNING)
                case.resolution_kind = "fixed" if fixed else rules.CLOSED_AT_SOURCE_KIND
            elif plan.new_state in OPEN_STATES:
                case.resolution_kind = None
            closing = plan.new_state == "resolved" and case.state in (*OPEN_STATES, "accepted_risk")
            case.state = plan.new_state
            case.state_since = now
            if planned_from == "accepted_risk":
                from app.services.ctem_accepted_risk_fixed import end_entry

                case.accepted_reason = case.accepted_until = None
                await end_entry(db, case, actor=SYSTEM_ACTOR, at=now, evidence=plan.evidence or "")
            _state_event(case, events, now)
            if closing:
                # A system close waits on nobody, as the loop's and a person's (#3560); a reopen cancels nothing.
                await cancel_on_close(db, case, state="resolved", actor=SYSTEM_ACTOR, actor_kind="system", now=now)
        # The source issues this read sees escalate the case, never relax it; a case of signals alone
        # keeps the severity of its decision record (ctem_case_loop.open_from_signal).
        still_open = [
            seen[m] for m, row in rows.items() if m in seen and (row.open or m in plan.reopen) and m not in plan.resolve
        ]
        still_open = [*still_open, *(seen[m] for m in plan.add if m in seen)]
        if case.id in flaws:
            # #6726: a flaw the acceptance does not cover never raises the priority of its case.
            still_open = [issue for issue in still_open if flaws[case.id].covers(issue)]
        if settled:
            # #2047: the CVEs that left the case no longer drive it; its priority is the one of those left.
            _reprioritize(db, case, _rerank, still_open, now)
        else:
            _reprioritize(db, case, _rank, still_open, now)
        if checkpoint:
            await checkpoint()
    grouping = rules.group_issues(issues)
    counts["no_known_fix"] = len(grouping.no_known_fix)
    counts["not_affected"] = len(grouping.not_affected)
    return counts


async def _keeps_acceptance(
    db: AsyncSession, case: CtemCase, plan: rules.CasePlan, *, now: datetime, events: PendingEvents | None
) -> bool:
    """Whether the state *plan* gives *case* is not written, for its accepted risk (#6841).

    An accepted case resolves only once all its entry covers is proven fixed; one resolved that way whose issues
    return with nothing new goes back under the same entry (written here).
    """
    from app.services import ctem_accepted_risk_fixed as fixed

    if case.state == "accepted_risk":
        await db.flush()
        in_inventory = plan.evidence == rules.FIXED_IN_INVENTORY
        why = await fixed.not_proven(db, case, now=now, inventory=in_inventory)
        if why:
            logger.info("CTEM #6841: case %s stays accepted: %s", case.id, why)
        return bool(why)
    return case.state == "resolved" and await fixed.restore(db, case, now=now, events=events)


async def remap_members(
    db: AsyncSession,
    *,
    organization_id: uuid.UUID,
    vertical: str,
    remap: dict[str, str | None],
    retired_line: str,
    actor: str = SYSTEM_ACTOR,
    events: PendingEvents | None = None,
    now: datetime | None = None,
) -> dict[str, int]:
    """Move the members a source re-keyed onto their new id, in place; answers the counts.

    *remap* maps ``source:old`` to ``source:new``, or to ``None`` to retire the member. A moved
    member keeps its row (so the case keeps its history, owner, tickets, SLA and validations);
    when the case already holds the new id (a duplicate joined since), the two rows merge into
    one, open when either was. A retired member leaves the case with *retired_line* in its
    history and counts neither open nor closed. Pinned issues follow their member. An open case
    whose members were all retired resolves with *retired_line* as its evidence: no member is
    left for a recompute to resolve it, so it would stay open with nothing to act on.
    """
    now = now or datetime.now(UTC)
    counts = {"remapped": 0, "merged": 0, "retired": 0, "resolved": 0}
    if not remap:
        return counts
    from app.services import ctem_accepted_risks as ledger

    cases = await _scope_cases(db, organization_id, vertical)
    members = await _members(db, [c.id for c in cases])
    for case in cases:
        rows = {f"{r.source}:{r.external_id}": r for r in members.get(case.id, [])}
        had_members = bool(rows)
        pinned = list(case.pinned_issues or [])
        for old, new in remap.items():
            row = rows.get(old)
            if row is None:
                continue
            if new is None:
                await db.delete(row)
                rows.pop(old)
                pinned = [p for p in pinned if p != old]
                db.add(_event(case.id, actor, "note", issue=old, reason=retired_line, at=now))
                counts["retired"] += 1
                continue
            kept = rows.get(new)
            if kept is not None:
                kept.open = kept.open or row.open
                await db.delete(row)
                counts["merged"] += 1
            else:
                row.source, row.external_id = _split_member(new)
                rows[new] = row
                counts["remapped"] += 1
            rows.pop(old)
            pinned = list(dict.fromkeys(new if p == old else p for p in pinned))
            db.add(
                _event(
                    case.id,
                    actor,
                    "note",
                    issue=new,
                    from_value=old,
                    to_value=new,
                    reason=f"{retired_line}: {old} is now {new}",
                    at=now,
                )
            )
        await ledger.rekey_issues(db, case.id, remap)
        if pinned != list(case.pinned_issues or []):
            case.pinned_issues = pinned
        if had_members and not rows and case.state in OPEN_STATES:
            db.add(
                _event(
                    case.id,
                    SYSTEM_ACTOR,
                    "state",
                    from_value=case.state,
                    to_value="resolved",
                    evidence=retired_line,
                    at=now,
                )
            )
            case.state = "resolved"
            case.state_since = now
            # Its own kind (#3979): a filter on fixed closes never wakes for a re-key.
            case.resolution_kind = rules.RETIRED_KIND
            _state_event(case, events, now)
            # Nothing is left to act on: its open items and timers end with it (#3560).
            await cancel_on_close(db, case, state="resolved", actor=SYSTEM_ACTOR, actor_kind="system", now=now)
            counts["resolved"] += 1
    await db.flush()
    return counts


async def _source_signal(
    db: AsyncSession,
    organization_id: uuid.UUID,
    issue: SourceIssue,
    fix: rules.Remediation,
    now: datetime,
) -> tuple[Any, bool]:
    """Record the signal of one source issue keyed on *fix*, gated once when new; ``(row | None, created)``.

    Idempotent on the source, the external id and the fix key
    (``ctem_source_signals.signal_of``): a re-read moves ``last_seen_at``. A
    gate failure leaves the signal ``new`` for the on-demand pass.
    """
    from app.services import ctem_signals, ctem_source_signals

    inp = ctem_source_signals.signal_of(issue, fix)
    if inp is None:
        return None, False
    from app.services.ctem_signal_sources import excluded_sources, reader_excluded, source_key

    # #2583 note of 27 Nov 2026: the reader honours the source switches, read once per session.
    cache = db.info.setdefault("ctem_excluded_sources", {})
    if organization_id not in cache:
        cache[organization_id] = await excluded_sources(db, organization_id)
    if reader_excluded(cache[organization_id], inp.trigger_path, inp.source_provider):
        return None, False
    inp.evidence[ctem_signals.SOURCE_KEY_EVIDENCE] = source_key(inp.source_provider, "cases_reader")
    async with db.begin_nested():
        row, created = await ctem_signals.record_signal(
            db,
            organization_id=organization_id,
            signal=inp,
            recorded_via="listener",
            recorded_by=SYSTEM_ACTOR,
            now=now,
        )
    if created:
        await _gate(db, row, now)
    return row, created


async def _gate(db: AsyncSession, row: Any, now: datetime) -> None:
    """Run the scope gate on a source signal; a failure leaves it ``new`` for the on-demand pass (logged)."""
    import logging

    from app.services import ctem_scope_gate_store as gate_store

    try:
        async with db.begin_nested():
            # #1953: this pass holds signal row locks: no remote read (#2171).
            await gate_store.evaluate(db, row, now=now, remote_reads=False)
    except Exception:
        logging.getLogger(__name__).warning(
            "CTEM scope gate not run on source signal %s; it stays new", row.id, exc_info=True
        )


def _accepted_flaws(
    case: CtemCase, rows: list[CtemCaseIssue], flaws: Mapping[uuid.UUID | None, rules.AcceptedFlaws]
) -> rules.AcceptedFlaws | None:
    """What the acceptance of *case* covers (#6744); one not in the ledger yet keeps what it holds and takes nothing."""
    held = flaws.get(case.id)
    if held is None and case.state == "accepted_risk" and not case.demo:
        return rules.AcceptedFlaws(members=frozenset(f"{r.source}:{r.external_id}" for r in rows))
    return held


#: #6726: the flaws one recompute sends from accepted cases back to the scope gate at most; the next takes the rest.
LEAVE_MAX = 25
#: The note an accepted case's history gets for what the answered decision card did not list (#7282).
NOT_LISTED_NOTE = "not on the decision card the person accepted. It is decided on its own."
#: The devices that note names at most.
NOTED_DEVICES = 10
#: The note the accepted case's history gets for each flaw sent back.
LEFT_NOTE = "not among the flaws accepted on this case. It is decided on its own; the acceptance is unchanged."


async def _leave_acceptance(
    db: AsyncSession,
    case: CtemCase,
    rows: list[CtemCaseIssue],
    leaving: dict[str, SourceIssue],
    *,
    room: int,
    now: datetime,
    checkpoint: Callable[[], Awaitable[None]] | None,
) -> tuple[int, set[str]]:
    """Take from an accepted *case* the open issues *leaving* its acceptance does not cover (#6726).

    An open member row leaves the case; a closed one stays as history. The signals that recorded the issue go back
    through the scope gate, and one note says so. At most *room* issues; answers how many left and the ones that
    wait for a next recompute. An issue with neither an open row nor a signal here has nothing to leave.
    """
    from app.models.ctem_signal import CtemSignal
    from app.services.ctem_accepted_risks import source_issue_of

    state, since = case.state, case.state_since
    signals = (await db.execute(select(CtemSignal).where(CtemSignal.case_id == case.id))).scalars()
    recorded: dict[str, list[CtemSignal]] = {}
    for signal in signals:
        if (issue := source_issue_of(signal)) in leaving:
            recorded.setdefault(issue, []).append(signal)
    held = {f"{r.source}:{r.external_id}": r for r in rows}
    owed = [m for m in leaving if m in recorded or (m in held and held[m].open)]
    if not owed:
        return 0, set()
    if checkpoint:
        await db.refresh(case, with_for_update=True)
    if (case.state, case.state_since) != (state, since):
        return 0, set(owed)  # Decided again since the read: the next recompute reads that decision.
    going, waiting = owed[: max(room, 0)], set(owed[max(room, 0) :])
    if going:
        case.pinned_issues = [p for p in case.pinned_issues or [] if p not in going]
    for member_id in going:
        gone = [held[member_id]] if member_id in held and held[member_id].open else []
        for signal in recorded.get(member_id, []):
            gone += [held[ref]] if (ref := f"signal:{signal.id}") in held else []
            signal.case_id, signal.state, signal.updated_at = None, "new", now
        for row in gone:
            await db.delete(row)
            rows.remove(row)
        name = leaving[member_id].cve or leaving[member_id].name
        db.add(_event(case.id, SYSTEM_ACTOR, "note", issue=member_id, reason=f"{name}: {LEFT_NOTE}", at=now))
        await db.flush()
        for signal in recorded.get(member_id, []):
            await _gate(db, signal, now)
    if going and checkpoint:
        await checkpoint()
    return len(going), waiting


async def _case_of_signal(
    db: AsyncSession, signal: Any, *, vertical: str, events: PendingEvents | None, now: datetime
) -> CtemCase | None:
    """The case a source signal opened or joined: ``open_from_signal`` is the only way in (#1529)."""
    from app.services import ctem_case_loop as loop

    if signal.case_id is not None:
        return await db.get(CtemCase, signal.case_id)
    from app.services import ctem_case_opening

    # #1951: while case opening is paused the signal waits, confirmed with no case.
    if not await ctem_case_opening.is_on(db, vertical):
        return None
    # A case opened here is stamped when it is written, not at the start of the read (*now*), which
    # can be minutes earlier on a long source read (ctem-case-stamps-pass-start-not-creation).
    opened_at = max(now, datetime.now(UTC))
    async with db.begin_nested():
        return await loop.open_from_signal(db, signal, vertical=vertical, events=events, now=opened_at)


async def expire_acceptances(db: AsyncSession, *, now: datetime | None = None, events: Any = None) -> int:
    """Return every case whose accepted risk expired to ``new``, or resolve it when nothing is left to fix (#6841).

    How many moved. The caller commits, then publishes *events*.
    """
    from app.services.ctem_accepted_risk_fixed import EXPIRED, close_if_fixed

    now = now or datetime.now(UTC)
    rows = (
        await db.execute(
            select(CtemCase).where(
                CtemCase.state == "accepted_risk", CtemCase.accepted_until <= now, CtemCase.demo.is_(False)
            )
        )
    ).scalars()
    expired = 0
    for case in list(rows):
        if not rules.expired_acceptance(case.state, case.accepted_until, now):
            continue
        try:
            async with db.begin_nested():
                fixed = await close_if_fixed(db, case, now=now, events=events)
        except Exception:  # not read is not fixed: the case reopens, as its date says
            logger.warning("CTEM #6841: case %s not read at its end date", case.id, exc_info=True)
            fixed = False
        if fixed:
            expired += 1
            continue
        db.add(
            _event(
                case.id,
                SYSTEM_ACTOR,
                "state",
                from_value="accepted_risk",
                to_value="new",
                reason=EXPIRED,
                at=now,
            )
        )
        case.state = "new"
        case.state_since = now
        expired += 1
    return expired


async def close_without_retest_answered(db: AsyncSession, case: CtemCase) -> bool:
    """Whether a person decided to close the case without its passing re-test (#1675, #4636, #6601).

    The newest answer on the close decides (``ctem_close_decision.newest_close_answer``): the
    ``ctem.close_without_retest`` card, or the option ``close_not_exposed`` on another ``ctem.`` gate (one card
    per intent, #4636). An answer that declined the close, or words nobody read yet, is no close.
    """
    from app.services import ctem_close_decision as close_decision

    newest = await close_decision.newest_close_answer(db, case)
    return newest is not None and newest.verdict == close_decision.CLOSES


async def dismissal_answer(db: AsyncSession, case_id: uuid.UUID) -> CtemCaseEvent | None:
    """The newest gate of the case a person answered with the close option (#2252), ``None`` when none.

    Read from the case's gate events (``ctem_case_loop.record_gate``: kind ``gate``,
    the outcome in ``to_value``, who answered in ``reason``, the option in ``evidence``).
    """
    rows = await db.scalars(
        select(CtemCaseEvent)
        .where(
            CtemCaseEvent.case_id == case_id,
            CtemCaseEvent.kind == "gate",
            CtemCaseEvent.to_value == "answered",
        )
        .order_by(CtemCaseEvent.at.desc())
    )
    return next((row for row in rows if rules.closes_case(row.evidence)), None)


async def update_case(
    db: AsyncSession,
    case: CtemCase,
    *,
    actor: str,
    actor_kind: str,
    state: str | None = None,
    resolution_kind: str | None = None,
    owner_user_id: uuid.UUID | None = None,
    clear_owner: bool = False,
    team: Any = None,
    set_team: bool = False,
    due_at: datetime | None = None,
    reason: str | None = None,
    evidence: str | None = None,
    accepted_until: datetime | None = None,
    note: str | None = None,
    relevance: dict[str, Any] | None = None,
    exposure_read: dict[str, Any] | None = None,
    now: datetime | None = None,
    events: PendingEvents | None = None,
    recorded_for: str | None = None,
    acceptance_answered: bool = False,
    acting_agent: str | None = None,
    decided_in_words_by: str | None = None,
    decision_item_id: str | None = None,
    closed_by_level: str = "",
    close_held: str = "",
    side_report: list[dict[str, Any]] | None = None,
    accepted: Acceptance | None = None,
) -> CtemCase:
    """Change owner, due date, note or state of one case; every change is an event.

    A new owner (Start, a reassignment, a clear) also queues ``ctem_case.owner_changed`` on
    *events* (#4053), raised by the caller's ``publish_pending`` after its commit; an owner
    written unchanged queues nothing. A move from a closed state back into an open one queues
    ``ctem_case.reopened`` the same way (#4231), one event per reopen.

    One owner (#5271): *set_team* with *team* (a ``ctem_case_owner.Team``) gives the case to that team
    alone (no person); *owner_user_id* gives it to that person alone (the team is cleared); *clear_owner*
    clears both. Any other change keeps the owner as it is.

    *relevance* (#5329) is the analyst's relevance record of the scoping verdict *note* states: one
    ``relevance`` event at the note's instant, which the case header reads instead of the note's words.
    It is refused without a ``Verdict scoping:`` note.

    *exposure_read* (#5355) is what the agent read to state that verdict: the sources read and those
    not readable, one ``exposure_read`` event at the note's instant, which the Exposure panel of the
    case header reads. It is refused without a ``Verdict scoping:`` note too.

    *recorded_for* (#5723) is the person an agent acts for: the side findings the close guard records
    become signals recorded for that person, the agent (*actor*) kept in ``recorded_by_agent_id``.

    *acceptance_answered* (#6001): the caller checked that a person answered a gate decision of this case
    with an accept; ``accepted_risk`` is then set (or, on a case already accepted, its reason and review
    date edited, one ``state`` event, ``state_since`` kept) as that decision says, by an agent too. The
    *actor* is then the person whose decision is applied; *acting_agent* names the agent that applies it
    (the side findings it records keep that agent, never the person, as ``recorded_by_agent_id``).

    *decided_in_words_by* (#6279): the caller checked that this person answered a decision of this case in their
    own words (``ctem_gate_answer.person_answered_decision``: answered, a user id, no component on their behalf)
    and the agent read a close in them: a dismissal or a close without its re-test is that person's decision, as
    the option ``reject_and_close`` or ``close_not_exposed`` would be. The words are never re-read here. On a
    ``resolved`` close it is also the person who chose the close option of any decision of this case (#6506, #6601,
    ``ctem_gate_answer.answered_close``).

    *decision_item_id* (#6646) names that decision. An agent's ``not_relevant`` close the scoping or a proven
    exposure holds reads what the person answered and when on it (``ctem_not_relevant_close.held``).

    *closed_by_level* (#6601) is the level or the pin, and the fleet, the platform found lets this ``resolved``
    close run without its re-test (``ctem_close_decision.level_close``); *close_held* why it does not, for the
    refusal. Never set from what an agent wrote.

    *accepted* (#6744) says who accepted the risk and how, for the ledger; without it a person's own write is
    theirs on the case page, and any other is not known.

    The caller has checked that the actor sees the case and, for a new owner,
    that the owner sees it too (``ctem_cases_view.owner_sees``). Raises
    :class:`ctem_cases.CaseRuleError` when the state rules refuse it; nothing
    is written then.
    """
    now = now or datetime.now(UTC)
    due_at = rules.as_utc(due_at)
    accepted_until = rules.as_utc(accepted_until)
    relevance_evidence: str | None = None
    new_relevance: dict[str, Any] | None = None
    if relevance is not None:
        from app.services import ctem_case_loop as scoping

        if scoping.scoping_verdict(note) is None:
            raise rules.CaseRuleError(scoping.scoping_verdict_required("relevance"))
        new_relevance = scoping.relevance_record(relevance)
        relevance_evidence = json.dumps(new_relevance, sort_keys=True)
    exposure_evidence: str | None = None
    if exposure_read is not None:
        from app.services import ctem_case_loop as scoping

        if scoping.scoping_verdict(note) is None:
            raise rules.CaseRuleError(scoping.scoping_verdict_required("exposure_read"))
        exposure_evidence = json.dumps(scoping.exposure_read_record(exposure_read), sort_keys=True)
    previous_team = getattr(case, "owner_group_id", None)
    if clear_owner:
        new_owner, new_team = None, None
    elif set_team and team is not None:
        new_owner, new_team = None, team.id
    elif owner_user_id is not None:
        new_owner, new_team = owner_user_id, None
    else:
        new_owner, new_team = case.owner_user_id, previous_team
    owned = new_owner if new_owner is not None else new_team
    dismissal: CtemCaseEvent | None = None
    if resolution_kind is not None and state is None:
        raise rules.CaseRuleError("resolution_kind goes with a state change")
    if state is None:
        rules.check_owner(case.state, owned)
    else:
        answered = False
        if resolution_kind == rules.DISMISSED and actor_kind != "user" and not decided_in_words_by:
            dismissal = await dismissal_answer(db, case.id)
        trigger_path = getattr(case, "trigger_path", None)
        if (
            state in ("resolved", "mitigated_watching")
            and actor_kind != "user"
            and (
                state == "mitigated_watching"
                or getattr(case, "validation_plan", False)
                or trigger_path == rules.CONTROL_DECAY_PATH
            )
            and not check_results.passing(rules.latest_validation(getattr(case, "validations", None)))
        ):
            answered = (
                bool(decided_in_words_by)
                or (state == "resolved" and bool(closed_by_level))
                or await close_without_retest_answered(db, case)
            )
        not_relevant_held: str | None = None
        if state == "resolved" and resolution_kind == rules.NOT_RELEVANT and actor_kind == "agent":
            from app.services import ctem_not_relevant_close as not_relevant

            # #6415, #6646: the scoping (this write's note first) or a proven exposure holds an agent's close until
            # a person decided it.
            not_relevant_held = await not_relevant.held(
                db, case, now=now, note=note, relevance=new_relevance, decision_item_id=decision_item_id
            )
        rules.check_transition(
            current=case.state,
            target=state,
            actor_kind=actor_kind,
            owner_user_id=owned,
            reason=reason,
            evidence=evidence,
            accepted_until=accepted_until,
            no_end_date=accepted is not None and accepted.no_end_date,
            now=now,
            validation_plan=bool(getattr(case, "validation_plan", False)),
            validations=getattr(case, "validations", None),
            close_without_retest_answered=answered,
            resolution_kind=resolution_kind,
            dismissal_answered=dismissal is not None or bool(decided_in_words_by),
            trigger_path=trigger_path,
            acceptance_answered=acceptance_answered,
            not_relevant_held=not_relevant_held,
            close_held=close_held,
        )
        if case.state in OPEN_STATES and state in CLOSED_STATES:
            from app.services import ctem_case_side_findings as side

            # #4994: the side findings of the case become signals before any close; one that cannot
            # be recorded holds the close, with the reason. #6375: through the closer's own intake (an
            # agent's tool, a person's API), each outcome in *side_report* for the close's response.
            outcomes: list[Any] = []
            failed = await side.record_pending_before_close(
                db,
                case,
                actor=actor,
                now=now,
                pending=outcomes,
                recorded_by=recorded_for,
                agent_id=(acting_agent or actor) if actor_kind == "agent" and recorded_for else None,
                recorded_via=side.CLOSER_INTAKE.get(actor_kind, "listener"),
                report=side_report,
            )
            if failed:
                raise rules.CaseRuleError(side.held_close_message(failed))
            side.merge_pending(events, outcomes)
    previous_owner = case.owner_user_id
    from app.services.ctem_case_owner import owner_value

    owner_from = owner_value(case.owner_user_id, previous_team)
    owner_to = owner_value(new_owner, new_team)
    if new_owner != case.owner_user_id or new_team != previous_team:
        # #5363: an owner event is written only when the owner it names changes (a person kept under the same
        # team is no change a reader sees: never a "Samuel Hassine -> Samuel Hassine" row).
        if owner_from != owner_to:
            db.add(
                _event(
                    case.id,
                    actor,
                    "owner",
                    # A person is their id, a team ``group:<id>`` (#5271).
                    from_value=owner_from,
                    to_value=owner_to,
                    at=now,
                )
            )
        case.owner_user_id = new_owner
        case.owner_group_id = new_team
        # #5151: the pending decision cards follow the new owner (damped), else its fallback chain.
        from app.services import ctem_decision_routing as decision_routing

        # No flush here: the routing savepoint (begin_nested) flushes the new owner first, and a
        # failure there is logged, never raised, so the owner change cannot fail on routing.
        await decision_routing.move_pending_cards(db, case, now=now)
    # #6869: confirming the date shown (the SLA) chooses it too: it no longer moves with the SLA.
    if due_at is not None and (due_at != (shown_due := case_due.due_of(case)) or not case_due.is_chosen(case)):
        db.add(
            _event(
                case.id,
                actor,
                "due",
                from_value=shown_due.isoformat() if shown_due and shown_due != due_at else None,
                to_value=due_at.isoformat(),
                at=now,
            )
        )
        case.due_at = due_at
        case.due_set_by = actor[:64]
    if note and note.strip():
        text_ = note.strip()
        if actor_kind == "agent":
            from app.services.ctem_case_audit import readable_note

            # Written for a person (#4361): ids, keys and tool names to the References line, a headline first.
            text_ = readable_note(text_, now=now) or text_
        db.add(_event(case.id, actor, "note", reason=text_, at=now))
        from app.services import ctem_case_loop as loop

        if relevance_evidence is not None:
            # The figures the header shows (#5329), at the note's instant, never parsed from its words.
            db.add(_event(case.id, actor, loop.RELEVANCE_KIND, evidence=relevance_evidence, at=now))
        if exposure_evidence is not None:
            # What the agent read for its exposure verdict (#5355), at the note's instant.
            db.add(_event(case.id, actor, loop.EXPOSURE_READ_KIND, evidence=exposure_evidence, at=now))

        # The SLA follows the newest scoping verdict (#4312): unproven keeps it indicative.
        loop.apply_scoping_verdict(case, loop.scoping_verdict(note))
    if state is None and case.state == "accepted_risk" and (new_owner, new_team) != (previous_owner, previous_team):
        from app.services import ctem_accepted_risks as ledger

        await ledger.follow_case(db, case, actor=actor, at=now)
    if state is None and (reason or "").strip():
        # #6126: a reason sent alone is never dropped: on an accepted case a person edits its reason
        # (audited, nothing else moves); anywhere else it is refused, so nothing is silently lost.
        if actor_kind != "user":
            raise rules.CaseRuleError(REASON_ALONE_AGENT)
        if edit_accepted_reason(db, case, reason or "", person=actor, now=now):
            await follow_accepted_reason(db, case, person=actor, now=now)
    if state is not None:
        closing = case.state in OPEN_STATES and state in CLOSED_STATES
        reopening = case.state in CLOSED_STATES and state in OPEN_STATES
        was_accepted = case.state == "accepted_risk"
        reason_text = (reason or "").strip()
        evidence_text = (evidence or "").strip()
        if resolution_kind == rules.DISMISSED:
            # The person and their reason stay on the history; none given is said (#2252).
            who = (
                (dismissal.reason or "a person").strip()
                if dismissal is not None
                else (decided_in_words_by or "a person")
            )
            reason_text = reason_text or rules.NO_REASON_GIVEN
            evidence_text = evidence_text or f"dismissed by {who}: not relevant, no action"
        db.add(
            _event(
                case.id,
                actor,
                "state",
                from_value=case.state,
                to_value=state,
                reason=reason_text[:2000] or None,
                evidence=evidence_text[:2000] or None,
                at=now,
            )
        )
        if rules.ends_validation_plan(bool(getattr(case, "validation_plan", False)), state, resolution_kind):
            # A scoping close owes no re-test (#4466): the plan ends, named in the history.
            case.validation_plan = False
            ended = f"{rules.VALIDATION_PLAN_ENDED}: {evidence_text}" if evidence_text else rules.VALIDATION_PLAN_ENDED
            db.add(_event(case.id, actor, "note", reason=ended[:2000], at=now))
        if case.state != state:
            # #6001: an edit of an accepted case's reason or date keeps the time it was accepted.
            case.state_since = now
        case.state = state
        if resolution_kind is not None:
            case.resolution_kind = resolution_kind
        elif state == "resolved":
            # A resolved case always says how it was closed (#2675).
            case.resolution_kind = rules.derived_resolution_kind(getattr(case, "validations", None))
        elif state in OPEN_STATES:
            # Reopened: how it was closed no longer applies (as the loop's own reopen does).
            case.resolution_kind = None
        if state == "accepted_risk":
            case.accepted_reason = (reason or "").strip()
            case.accepted_until = accepted_until
        else:
            case.accepted_reason = None
            case.accepted_until = None
        await _write_accepted_risk(db, case, was_accepted, accepted, actor=actor, actor_kind=actor_kind, now=now)
        if closing:
            await cancel_on_close(db, case, state=state, actor=actor, actor_kind=actor_kind, now=now)
            if state == "resolved" and case.resolution_kind in (rules.NOT_RELEVANT, rules.DISMISSED):
                from app.services.ctem_case_loop import settle_waiting_of_closed_cause

                # #5600: a coverage roll-up closed with no action takes its cause's waiting blind spots
                # with it, else the next case-opening pass opens the cause's case again.
                await settle_waiting_of_closed_cause(db, case, now=now)
        if reopening:
            # A person's or an agent's reopen is a reopen for the loop (#4231): ``ctem_case.reopened``
            # is raised after the caller's commit, its id stamped with this reopen, so the owner's
            # "Case opened or reopened" automation runs the case again and files fresh gates.
            _state_event(case, events, now)
    if new_owner != previous_owner or new_team != previous_team:
        from app.services import ctem_case_loop as loop

        # Queued last, so the payload carries the state this same write set (Start: remediating).
        loop.queue_owner_changed(
            events,
            case,
            from_owner=str(previous_owner) if previous_owner else None,
            to_owner=str(new_owner) if new_owner else None,
            owner_kind=loop.OWNER_KIND_PERSON,
            at=now,
            from_team=str(previous_team) if previous_team else None,
            to_team=str(new_team) if new_team else None,
        )
    return case


#: The history kind of an edit of an accepted case's reason (#6126).
ACCEPTED_REASON_KIND = "accepted_reason"
#: The refusal of a reason sent with no state on a case that is not accepted (#6126).
REASON_NEEDS_STATE = (
    "a reason alone edits only the reason of a case in accepted_risk; this case is {state}: "
    "send it with a state change, or as a note"
)
#: The refusal of a reason sent alone through the store by an agent (#6126): update_ctem_case names the person.
REASON_ALONE_AGENT = "an agent edits an accepted case's reason only for a person it names (reason_by)"


async def set_priority(
    db: AsyncSession, case: CtemCase, priority: str, *, actor: str, reason: str, now: datetime | None = None
) -> bool:
    """#7180: give an open case the *priority* an agent judged right, its SLA with it; whether it changed.

    One ``note`` event says from what to what and why, and one ``sla`` event the date that moved. A more urgent
    signal that joins later raises it again. A case whose findings a source still reports is never put below them:
    the next read would raise it back (:func:`_rank`). Raises :class:`ctem_cases.CaseRuleError` when refused; the
    caller holds the case and commits.
    """
    from app.services import ctem_case_loop as loop
    from app.services.ctem.signals.case_link import SIGNAL_SOURCE
    from app.services.organization import profile as org_context

    if priority not in loop.DEFAULT_SLA_HOURS:
        raise rules.CaseRuleError(f"unknown priority {priority!r}: one of {', '.join(loop.DEFAULT_SLA_HOURS)}")
    if not reason.strip():
        raise rules.CaseRuleError("a priority needs a reason (what you read that makes it right)")
    if case.state not in OPEN_STATES:
        raise rules.CaseRuleError(f"the priority of a closed case ({case.state}) does not change")
    if case.severity == priority:
        return False
    if loop.severity_rank(priority) > loop.severity_rank(case.severity):
        reported = select(CtemCaseIssue.id).where(
            CtemCaseIssue.case_id == case.id, CtemCaseIssue.source != SIGNAL_SOURCE, CtemCaseIssue.open.is_(True)
        )
        if (await db.execute(reported.limit(1))).first() is not None:
            raise rules.CaseRuleError("the priority follows the findings a source still reports on this case")
    now = now or datetime.now(UTC)
    _row, profile = await org_context.current_profile(db, case.organization_id)
    hours = getattr(profile.prioritization_policy.sla_hours, priority.lower())
    before = case_due.urgency_of(case)
    case.severity = priority
    case_due.move_sla(case, now + timedelta(hours=hours))
    line = f"Priority {before[0] or 'none'} -> {priority}: {reason.strip()}"
    db.add(_event(case.id, actor, "note", reason=line[:2000], at=now))
    if (moved := case_due.moved_event(case, before, now)) is not None:
        db.add(moved)
    return True


async def _write_accepted_risk(
    db: AsyncSession,
    case: CtemCase,
    was_accepted: bool,
    accepted: Acceptance | None,
    *,
    actor: str,
    actor_kind: str,
    now: datetime,
) -> None:
    """Keep the accepted-risk ledger (#6744) with the state *case* was just given: written, corrected or ended."""
    from app.services import ctem_accepted_risks as ledger

    if case.state != "accepted_risk":
        if was_accepted:
            await ledger.end_for_case(db, case, actor=actor, at=now, reason=f"the case moved to {case.state}")
        return
    if accepted is None:
        person = ledger.person_id(actor) if actor_kind == "user" else None
        accepted = ledger.Acceptance(person, now, *(("case", None, "person") if person else ()))
    if was_accepted and await ledger.follow_case(db, case, actor=actor, at=now, accepted=accepted):
        return
    left = await ledger.accept_case(db, case, actor=actor, at=now, accepted=accepted)
    if left:
        # #7282: what the decision card did not list is not accepted: the gate decides it on its own.
        from app.services.ctem_case_title_count import follow_devices

        notes = {one.signal.id: not_listed_note(one.signal, one.devices) for one in left}
        await _send_back(db, case, [one.signal for one in left], now=now, notes=notes)
        await follow_devices(db, case, now=now)


def not_listed_note(signal: Any, devices: Sequence[str]) -> str:
    """The history note of a signal sent back because the answered decision card did not list it (#7282). Pure."""
    name = signal.subject_label or signal.subject_ref
    shown = ", ".join(devices[:NOTED_DEVICES])
    more = f" and {len(devices) - NOTED_DEVICES} more" if len(devices) > NOTED_DEVICES else ""
    where = f" on {shown}{more}" if devices and list(devices) != [name] else ""
    return f"{name}{where}: {NOT_LISTED_NOTE}"


def edit_accepted_reason(
    db: AsyncSession,
    case: CtemCase,
    reason: str,
    *,
    person: str,
    relayed_by: str | None = None,
    now: datetime | None = None,
) -> bool:
    """Edit the reason of a case in ``accepted_risk`` in *person*'s words (#6126); False when it is unchanged.

    One ``accepted_reason`` event, written as *person*: reason the new words, evidence the JSON
    ``{previous, relayed_by}`` (the previous words, the agent that relayed the new ones or ``None``), structured
    so the page renders it through its catalog, never a stored English sentence (UX round 1 on #6132, B2).
    The state, ``state_since`` and
    ``accepted_until`` are kept, no decision card is filed and the loop is not asked to run again.
    Raises :class:`ctem_cases.CaseRuleError` on a case in any other state or on an empty reason.
    """
    if case.state != "accepted_risk":
        raise rules.CaseRuleError(REASON_NEEDS_STATE.format(state=case.state))
    text_ = (reason or "").strip()[:2000]
    if not text_:
        raise rules.CaseRuleError("the accepted reason cannot be empty")
    previous = (getattr(case, "accepted_reason", None) or "").strip()
    if text_ == previous:
        return False
    evidence = json.dumps({"previous": previous or None, "relayed_by": relayed_by or None}, ensure_ascii=False)
    db.add(
        _event(
            case.id,
            person,
            ACCEPTED_REASON_KIND,
            reason=text_,
            evidence=evidence,
            at=now or datetime.now(UTC),
        )
    )
    case.accepted_reason = text_
    return True


def note_accepted_change(db: AsyncSession, case: CtemCase, *, actor: str, reason: str, now: datetime) -> None:
    """Record on an accepted *case* that its accepted risk was corrected from the ledger (#6744)."""
    until = f"{case.accepted_until:%Y-%m-%d}" if case.accepted_until else "no end date"
    db.add(_event(case.id, actor, "note", reason=f"Accepted risk corrected, ends: {until}. {reason}"[:2000], at=now))


async def follow_accepted_reason(db: AsyncSession, case: CtemCase, *, person: str, now: datetime) -> None:
    """Give the ledger entry of *case* the reason *person* just gave it, their own words."""
    from app.services import ctem_accepted_risks as ledger

    accepted = ledger.Acceptance(by=ledger.person_id(person), reason_source="person")
    await ledger.follow_case(db, case, actor=person, at=now, accepted=accepted)


#: The result written on a work item a close cancelled (#2494).
CLOSED_ITEM_RESULT = "Cancelled: CTEM case {case_id} moved to {state} by {who}: nothing is left to decide."
#: The outcome written on a timer a close cancelled (#2494).
CLOSED_TIMER_OUTCOME = "cancelled: CTEM case {case_id} moved to {state}"
#: The result written on a work item of a case a merge folded away (#4379).
MERGED_ITEM_RESULT = (
    "Cancelled: CTEM case {case_id} was merged into {survivor_id}: this item ended with it; "
    "the survivor's own loop decides again."
)
#: The outcome written on a timer of a case a merge folded away (#4379).
MERGED_TIMER_OUTCOME = "cancelled: CTEM case {case_id} merged into {survivor_id}"


async def cancel_on_close(
    db: AsyncSession,
    case: CtemCase,
    *,
    state: str,
    actor: str,
    actor_kind: str,
    now: datetime,
    closed_at: datetime | None = None,
) -> int:
    """Cancel the open work items and armed timers of a case a person, an agent or the loop just closed (#2494, #3337).

    A closed case waits on nobody: its pending gates leave the bell and its loop
    items and reminders stop, as a delete and a retired-asset resolve already do
    (one helper, ``ctem_case_delete.cancel_case_work``). An agent closing the case
    from the run that answers one of its items keeps that held item, to complete it
    itself. A reopen (an expired acceptance, a manual reopen) files fresh items.
    *closed_at* (the cleanup of an earlier close, #3560): only the items, timers and
    evidence requests filed at or before it end; what came after is new work.
    Every gate still waiting gets its closing answer, option ``closed_with_case``
    (``ctem_gate_answer.pair_waits_on_close``, #4677), whoever closed it.
    Answers how many items were cancelled.
    """
    from app.services.ctem_case_delete import cancel_case_work

    if actor_kind == "user":
        who = f"a person ({actor})"
    elif actor_kind == "system":
        # The loop's own close (a rescan at source, a passing validation, #3337).
        who = "the platform"
    else:
        who = f"{actor_kind} {actor}"
    items, _ = await cancel_case_work(
        db,
        case,
        item_result=CLOSED_ITEM_RESULT.format(case_id=case.id, state=state, who=who),
        timer_outcome=CLOSED_TIMER_OUTCOME.format(case_id=case.id, state=state),
        now=now,
        keep_held=actor_kind != "user",
        # The close is the decision: its cancelled loop item counts (#3251).
        count_decision=True,
        filed_before=closed_at,
        # A PIR desk draft card goes to the desk, never cancelled with the case (#5660).
        ended=f"moved to {state}",
    )
    if actor_kind == "system":
        # A case the platform closed asks no more facts (#3560): a reopen files fresh requests.
        await answer_open_evidence_requests(db, case, now=now, asked_before=closed_at)
    from app.services.ctem_gate_answer import pair_waits_on_close

    # A closed case waits on nobody (#4677): every gate still waiting is answered closed_with_case.
    await pair_waits_on_close(db, case, now=now)
    return len(items)


#: The answer written on an evidence request a system close made obsolete (#3560).
OBSOLETE_EVIDENCE_REQUEST = "obsolete: case closed by the platform"


async def answer_open_evidence_requests(
    db: AsyncSession, case: CtemCase, *, now: datetime, asked_before: datetime | None = None
) -> int:
    """Answer every open evidence request of *case* as obsolete (#3560); answers how many.

    One ``evidence_request`` event ``answered`` per open request, naming the same thing
    (``ctem_gate_order.open_evidence_requests`` then lists none), its evidence
    :data:`OBSOLETE_EVIDENCE_REQUEST`. With *asked_before*, a request last opened after it
    is new and stays open. The caller commits.
    """
    from app.services.ctem_gate_order import open_evidence_requests

    rows = await db.execute(
        select(CtemCaseEvent)
        .where(CtemCaseEvent.case_id == case.id, CtemCaseEvent.kind == "evidence_request")
        .order_by(CtemCaseEvent.at.asc())
    )
    history = list(rows.scalars())
    pending = open_evidence_requests(history)
    if asked_before is not None:
        bound = rules.as_utc(asked_before)
        opened: dict[str, datetime | None] = {}
        for event in history:
            if event.to_value != "answered":
                opened[" ".join(str(event.reason or "").lower().split())] = rules.as_utc(event.at)
        pending = [
            what
            for what in pending
            if (at := opened.get(" ".join(what.lower().split()))) is None or bound is None or at <= bound
        ]
    for what in pending:
        db.add(
            _event(
                case.id,
                SYSTEM_ACTOR,
                "evidence_request",
                to_value="answered",
                reason=what,
                evidence=OBSOLETE_EVIDENCE_REQUEST,
                at=now,
            )
        )
    return len(pending)


#: Most closed cases one sweep heals (#3560).
ORPHAN_HEAL_BATCH = 200


async def cancel_orphaned_close_work(
    db: AsyncSession, *, now: datetime | None = None, batch: int = ORPHAN_HEAL_BATCH
) -> int:
    """End the work a close left open on a closed case (#3560); answers how many cases were healed.

    The closes before #3337 and #3563 cancelled nothing, so a case already in a closed state
    can still carry open ``ctem:`` items (a gate on the bell, a loop item going overdue). A
    closed case with an open item filed (created, or requeued) at or before its close (``state_since``) gets
    :func:`cancel_on_close` as the system actor: its open items and armed timers end, a held
    item (a run's or an active flow's) stays with it, its open evidence requests are answered.
    An item, a timer or an evidence request filed after the close is new work: it never
    selects the case and the heal leaves it open. Idempotent: a healed case has no such
    item left. At most *batch* cases per call. The caller commits.
    """
    from app.models.flow_run import FLOW_RUN_ACTIVE_STATUSES, FlowRun
    from app.models.work_item import WORK_ITEM_TERMINAL_STATUSES, WorkItem
    from app.services.ctem_case_delete import filed_at
    from app.services.work_item_ctem_case import CTEM_KEY_PREFIX, case_id_of

    now = now or datetime.now(UTC)
    flow_holds = (
        select(FlowRun.id)
        .where(
            FlowRun.status.in_(FLOW_RUN_ACTIVE_STATUSES),
            FlowRun.trigger_context["work_item_id"].astext == cast(WorkItem.id, String),
        )
        .exists()
    )
    rows = (
        await db.execute(
            select(WorkItem.correlation_key, WorkItem.payload, WorkItem.created_at).where(
                WorkItem.status.notin_(WORK_ITEM_TERMINAL_STATUSES),
                WorkItem.correlation_key.startswith(CTEM_KEY_PREFIX),
                # A held item stays with its run: it never selects its case again.
                or_(
                    WorkItem.status.notin_(("claimed", "in_progress")),
                    and_(WorkItem.claimed_by_run_id.is_(None), ~flow_holds),
                ),
            )
        )
    ).all()
    oldest: dict[uuid.UUID, datetime] = {}
    for key, payload, created in rows:
        case_id = case_id_of(key, payload)
        # A requeue files the item again: an item put back after the close is new work.
        created_at = filed_at(created, payload)
        if case_id is None or created_at is None:
            continue
        if case_id not in oldest or created_at < oldest[case_id]:
            oldest[case_id] = created_at
    if not oldest:
        return 0
    cases = (
        (await db.execute(select(CtemCase).where(CtemCase.id.in_(list(oldest)), CtemCase.state.in_(CLOSED_STATES))))
        .scalars()
        .all()
    )
    healed = 0
    for case in cases:
        if healed >= batch:
            break
        closed_at = rules.as_utc(case.state_since)
        if closed_at is None or oldest[case.id] > closed_at:
            continue
        await cancel_on_close(
            db, case, state=case.state, actor=SYSTEM_ACTOR, actor_kind="system", now=now, closed_at=closed_at
        )
        healed += 1
    return healed


def _request_key(column: Any) -> Any:
    """SQL twin of the key ``open_evidence_requests`` matches a request on: trimmed, lower case, spaces folded."""
    return func.lower(func.trim(func.regexp_replace(func.coalesce(column, ""), r"\s+", " ", "g")))


async def answer_orphaned_evidence_requests(
    db: AsyncSession, *, now: datetime | None = None, batch: int = ORPHAN_HEAL_BATCH
) -> int:
    """Answer the evidence requests a close left open on a closed case (#3589); answers how many cases were healed.

    A case the platform closed after #3337 and before #3567 had its items cancelled and its
    evidence requests left open, so no open item selects it for :func:`cancel_orphaned_close_work`.
    A closed case whose newest ``state`` event is the platform's close (system actor, to its
    current state) and whose request's newest event is ``open`` and at or before that close
    (``state_since``) gets :func:`answer_open_evidence_requests` bounded by that close, as the
    system actor: a request opened after the close is new and stays open, and never selects the
    case. A case a person or an agent closed keeps its requests open, as :func:`cancel_on_close`
    does, and is never selected. Idempotent: an answered request has a newer event. At most
    *batch* cases per call. The caller commits.
    """
    now = now or datetime.now(UTC)
    closed, later_state = aliased(CtemCaseEvent), aliased(CtemCaseEvent)
    closed_by_platform = (
        select(closed.id)
        .where(
            closed.case_id == CtemCase.id,
            closed.kind == "state",
            closed.to_value == CtemCase.state,
            closed.actor == SYSTEM_ACTOR,
            ~select(later_state.id)
            .where(later_state.case_id == closed.case_id, later_state.kind == "state", later_state.at > closed.at)
            .exists(),
        )
        .exists()
    )
    opened, later = aliased(CtemCaseEvent), aliased(CtemCaseEvent)
    newer = (
        select(later.id)
        .where(
            later.case_id == opened.case_id,
            later.kind == "evidence_request",
            later.at > opened.at,
            _request_key(later.reason) == _request_key(opened.reason),
        )
        .exists()
    )
    still_open = (
        select(opened.id)
        .where(
            opened.case_id == CtemCase.id,
            opened.kind == "evidence_request",
            or_(opened.to_value.is_(None), opened.to_value != "answered"),
            # A blank request is never listed open (``open_evidence_requests``): it would select forever.
            _request_key(opened.reason) != "",
            opened.at <= CtemCase.state_since,
            ~newer,
        )
        .exists()
    )
    cases = (
        (
            await db.execute(
                select(CtemCase)
                .where(
                    CtemCase.state.in_(CLOSED_STATES),
                    CtemCase.state_since.is_not(None),
                    closed_by_platform,
                    still_open,
                )
                .limit(batch)
            )
        )
        .scalars()
        .all()
    )
    healed = 0
    for case in cases:
        if await answer_open_evidence_requests(db, case, now=now, asked_before=rules.as_utc(case.state_since)):
            healed += 1
    return healed


async def create_manual_case(
    db: AsyncSession,
    *,
    organization_id: uuid.UUID,
    vertical: str,
    title: str,
    member_ids: Iterable[str],
    visible: set[str],
    actor: str,
    reason: str | None = None,
    events: PendingEvents | None = None,
    now: datetime | None = None,
    inherit: bool = True,
    report: Inheritance | None = None,
    issues: Mapping[str, SourceIssue] | None = None,
) -> CtemCase:
    """Split open issues out of their cases into a new manual case (``dev-docs/ctem-cases.md`` section 5).

    *inherit* (default true) copies the loop context the source cases agree on to
    the new case (#3111, ``ctem_case_split_inherit``): threat package with its
    analyst review, validation scenario, treatment plan, risk, tickets and
    validation results. *report*, when given, is filled with what was inherited
    and what the source cases differ on.

    *events* collects ``ctem_case.opened`` for the new case, published by the
    caller after its commit; without it the scheduled backfill announces it.

    ``member_ids`` are ``source:external_id`` of open issues of a case that
    the actor sees (*visible*, from the actor's own source read): an issue the
    actor cannot see is answered exactly like an unknown one. The new case
    pins them; the cases they leave get a ``split`` event. Raises
    :class:`ctem_cases.CaseRuleError` on an empty title, no member, or an id
    that is not an open issue of a case the actor sees.

    #5672: the signals of the moved issues move with them (``CtemSignal.case_id`` and their
    ``signal:<id>`` members), and the new case takes the fix keys those signals name that no
    member left behind still carries (a key both sides carry stays with the source: one owner
    per key). A source case left with no open member is folded into the new case in the same
    transaction (:func:`merge_cases`): an emptied case never stays open with its keys, SLA and
    decisions, and never takes a new signal.

    #5690: the new case takes a severity, SLA and due date (:func:`_split_priority`): the priority of the
    moved members the splitter's read holds (*issues*, ``member id -> SourceIssue``), else the most urgent
    severity of the origin cases with its earliest SLA. A source that keeps open members is re-ranked from
    the ones that read holds (:func:`_rerank`); a source that folds hands its own to the merge
    (:func:`merge_cases`), which never relaxes the new case's.

    #7243: the source cases are locked before they are read (:func:`_lock_sources`): a merge into one of them
    that commits meanwhile keeps its keys, pinned issues and members there.
    """
    now = now or datetime.now(UTC)
    title = (title or "").strip()
    if not title:
        raise rules.CaseRuleError("a case needs a title")
    wanted = list(dict.fromkeys(m.strip() for m in member_ids if m and m.strip()))
    if not wanted:
        raise rules.CaseRuleError("a case needs at least one issue")
    await _lock_sources(db, [m for m in wanted if m in visible], organization_id=organization_id, vertical=vertical)
    cases = {c.id: c for c in await _scope_cases(db, organization_id, vertical)}
    members = await _members(db, list(cases))
    rows = [r for held in members.values() for r in held if r.open]
    by_member = {f"{r.source}:{r.external_id}": r for r in rows if f"{r.source}:{r.external_id}" in visible}
    unknown = [m for m in wanted if m not in by_member]
    if unknown:
        raise rules.CaseRuleError(f"not an open issue of a case: {', '.join(unknown[:5])}")
    moved = [by_member[m] for m in wanted]
    origins = [cases[cid] for cid in dict.fromkeys(r.case_id for r in moved)]
    history = await events_of(db, [c.id for c in origins]) if inherit else {}
    signals, signal_rows = await _moved_signals(db, moved, members)
    keys = await _split_keys(db, origins, signals)
    severity, sla_due_at, due_at = _split_priority(origins, wanted, issues, now)
    dated = _split_due(origins, rules.as_utc(now) or now) if due_at is not None else None
    case = CtemCase(
        id=uuid.uuid4(),
        organization_id=organization_id,
        vertical=vertical,
        title=title[:300],
        remediation_kind="manual",
        keys=keys,
        pinned_issues=wanted,
        state="new",
        state_since=now,
        # #6024: the trigger path of the moved signals, never the column default.
        trigger_path=_split_trigger_path(signals, origins),
        severity=severity,
        sla_due_at=sla_due_at,
        due_at=due_at,
        # #6869: a date chosen on an origin stays chosen on the case it is split to.
        due_set_by=dated.due_set_by if dated is not None else None,
    )
    db.add(case)
    await db.flush()
    left: dict[uuid.UUID, list[str]] = {}
    for row, member_id in zip(moved, wanted, strict=True):
        left.setdefault(row.case_id, []).append(member_id)
        db.add(CtemCaseIssue(case_id=case.id, source=row.source, external_id=row.external_id, open=True))
        await db.delete(row)
    # #5672: the signals of the moved issues go with them, as a merge moves them (#1529).
    for row in signal_rows:
        db.add(CtemCaseIssue(case_id=case.id, source=row.source, external_id=row.external_id, open=row.open))
        await db.delete(row)
    for signal in signals:
        signal.case_id = case.id
        signal.updated_at = now
    db.add(_event(case.id, actor, "created", to_value="manual", reason=reason, at=now))
    gone = {id(r) for r in [*moved, *signal_rows]}
    emptied = [c.id for c in origins if not any(r.open for r in members.get(c.id, []) if id(r) not in gone)]
    if inherit:
        from app.services import ctem_case_split_inherit as split_inherit

        # #5672 review: a source that folds brings its own history events through merge_cases, and every
        # inherited event part is the same on every source, so copying them too would write each one twice.
        done = split_inherit.inherit(db, case, origins, history, actor=actor, now=now, copy_events=not emptied)
        if report is not None:
            report.sources, report.inherited, report.not_inherited = done.sources, done.inherited, done.not_inherited
    elif report is not None:
        report.enabled = False
    announce(db, case, events, now, reason="manual split")
    for source_id, ids in left.items():
        source = cases[source_id]
        source.pinned_issues = [p for p in (source.pinned_issues or []) if p not in wanted]
        # #5672: a source keeps only the keys its remaining members still carry.
        source.keys = [k for k in source.keys or [] if not _same_key(k, case.keys or [])]
        for member_id in ids:
            db.add(_event(source_id, actor, "split", issue=member_id, to_value=str(case.id), reason=reason, at=now))
        if source_id not in emptied and issues:
            # #5690: a source that keeps open members is re-ranked from what it keeps, as the splitter reads it.
            kept = [
                issues[m]
                for r in members.get(source_id, [])
                if r.open and id(r) not in gone and (m := f"{r.source}:{r.external_id}") in issues
            ]
            _reprioritize(db, source, _rerank, kept, now)
    if emptied:
        # #5672: an emptied source folds into the new case now: keys, signals, events and tickets move.
        await db.flush()
        await merge_cases(
            db,
            organization_id=organization_id,
            vertical=vertical,
            target_id=case.id,
            source_ids=emptied,
            actor=actor,
            reason=SPLIT_FOLD_REASON,
            now=now,
            born=now,
        )
    # #6683: a source keeps fewer devices, so the count its title ends with goes down.
    from app.services.ctem_case_title_count import follow_devices

    for source_id in left:
        if source_id not in emptied:
            await follow_devices(db, cases[source_id], now=now)
    return case


async def _lock_sources(db: AsyncSession, wanted: list[str], *, organization_id: uuid.UUID, vertical: str) -> None:
    """Lock the cases that hold the open issues *wanted* (:func:`locked_cases`, #7243).

    An issue may move to another case while the lock is awaited (its case was merged away), so the holders are
    read again until every one of them is locked.
    """
    issues = [_split_member(m) for m in wanted]
    query = select(CtemCaseIssue.case_id).where(
        tuple_(CtemCaseIssue.source, CtemCaseIssue.external_id).in_(issues), CtemCaseIssue.open.is_(True)
    )
    asked: set[uuid.UUID] = set()
    while owed := set((await db.execute(query)).scalars()) - asked:
        await locked_cases(db, owed, organization_id=organization_id, vertical=vertical)
        asked |= owed


#: What a busy split names (:func:`busy_answer`): it is given issues, not the cases it waits for.
SPLIT_SOURCE = "holding one of these issues"


#: #5672: the reason of the ``merge`` event that folds a case a manual split left with no open member.
SPLIT_FOLD_REASON = "emptied by a manual split: folded into the case its issues went to (#5672)"


def _same_key(key: str, keys: Iterable[str]) -> bool:
    """Whether *key* is one of *keys*, under its own spelling or its canonical one (#2558, #5672)."""
    from app.services.ctem_case_loop import canonical_key

    wanted = canonical_key(key)
    return any(k == key or canonical_key(k) == wanted for k in keys)


async def _moved_signals(
    db: AsyncSession, moved: list[CtemCaseIssue], members: dict[uuid.UUID, list[CtemCaseIssue]]
) -> tuple[list[Any], list[CtemCaseIssue]]:
    """The signals of the *moved* members, and their ``signal:<id>`` member rows left on the source cases (#5672).

    A ``signal:<id>`` member names its signal; a source issue member names the signals its source
    reader recorded on that case (``source_provider`` / ``source_external_id``).
    """
    from app.models.ctem_signal import CtemSignal
    from app.services.ctem.signals.case_link import SIGNAL_SOURCE

    clauses: list[Any] = []
    for row in moved:
        if row.source == SIGNAL_SOURCE:
            try:
                clauses.append(and_(CtemSignal.id == uuid.UUID(row.external_id), CtemSignal.case_id == row.case_id))
            except ValueError:
                continue
        else:
            clauses.append(
                and_(
                    CtemSignal.source_provider == row.source,
                    CtemSignal.source_external_id == row.external_id,
                    CtemSignal.case_id == row.case_id,
                )
            )
    if not clauses:
        return [], []
    signals: list[Any] = []
    for start in range(0, len(clauses), 200):
        query = select(CtemSignal).where(or_(*clauses[start : start + 200]))
        signals.extend(s for s in (await db.execute(query)).scalars() if s not in signals)
    taken = {(r.case_id, r.source, r.external_id) for r in moved}
    wanted = {(s.case_id, SIGNAL_SOURCE, str(s.id)) for s in signals}
    extra = [r for held in members.values() for r in held if (r.case_id, r.source, r.external_id) in wanted - taken]
    return signals, extra


async def _split_keys(db: AsyncSession, origins: list[CtemCase], signals: list[Any]) -> list[str]:
    """The fix keys the moved *signals* name that no signal left on their source case names (#5672).

    Each key comes under the source case's own spelling when it holds one. A key the members
    left behind still carry stays with the source alone: a recompute maps a key to one case.
    """
    from app.models.ctem_signal import CtemSignal
    from app.services.ctem_case_loop import fix_of

    if not signals:
        return []
    moved_ids = {s.id for s in signals}
    query = select(CtemSignal).where(CtemSignal.case_id.in_([c.id for c in origins]))
    staying: dict[uuid.UUID, list[str]] = {}
    for signal in (await db.execute(query)).scalars():
        if signal.id not in moved_ids and signal.case_id is not None:
            staying.setdefault(signal.case_id, []).append(fix_of(signal).key)
    by_case = {c.id: c for c in origins}
    keys: list[str] = []
    for signal in signals:
        key = fix_of(signal).key
        if _same_key(key, staying.get(signal.case_id, [])):
            continue
        origin = by_case.get(signal.case_id)
        spelled = [k for k in (origin.keys if origin is not None else None) or [] if _same_key(k, [key])]
        for found in spelled or [key]:
            if found not in keys:
                keys.append(found)
    return keys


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


async def _send_back(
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
    from app.services.ctem_accepted_risks import source_issue_of
    from app.services.ctem_settled_devices import named_devices

    if not left:
        return []
    refs = {f"signal:{s.id}" for s in left} | {i for s in left if (i := source_issue_of(s))}
    for row in (await _members(db, [case.id]))[case.id]:
        if f"{row.source}:{row.external_id}" in refs:
            await db.delete(row)
    case.pinned_issues = [p for p in case.pinned_issues or [] if p not in refs]
    devices: dict[str, list[str]] = {}
    for signal in left:
        await db.refresh(signal)
        found = named_devices(signal.subject_kind, signal.subject_ref, signal.evidence, signal.decision).names
        devices.setdefault(signal.subject_label or signal.subject_ref, []).extend(found)
        signal.case_id, signal.state, signal.updated_at = None, "new", now
        name = signal.subject_label or signal.subject_ref
        ref = f"signal:{signal.id}"
        said = (notes or {}).get(signal.id) or f"{name}: {LEFT_NOTE}"
        db.add(_event(case.id, SYSTEM_ACTOR, "note", issue=ref, reason=said[:2000], at=now))
    await db.flush()
    for signal in left:
        await _gate(db, signal, now)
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

    #7243: the survivor and the merged cases are locked, then read (:func:`locked_cases`), so two merges that
    share a case run one after the other and the second adds to what the first committed. A merged case another
    merge took meanwhile is unknown. A wait past :data:`CASE_LOCK_TIMEOUT` raises a lock wait
    (:func:`is_lock_wait`) with nothing changed: the tool and the API answer busy, a sweep retries its fold.

    #7250: the survivor takes the tickets of the merged cases and keeps every one that is not finished, however many
    (``services/ctem/core/case_tickets.py``), with the ticket creations nobody knows the outcome of.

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
    cases = await locked_cases(db, [target_id, *wanted], organization_id=organization_id, vertical=vertical)
    unknown = [str(c) for c in [target_id, *wanted] if c not in cases]
    if unknown:
        raise rules.CaseRuleError(f"not a case of this organization: {', '.join(unknown[:5])}")
    target = cases[target_id]
    # #5690: read before the merged cases are removed: a merged P1 and its SLA are never dropped.
    settled = await not_affected_cases(db, wanted)
    leaving: list[Any] = []
    if target.state == "accepted_risk":
        from app.services import ctem_accepted_risks as ledger

        brought = await _open_signals(db, wanted)
        leaving = [s for s in brought if not await ledger.takes(db, target, s, now=now)]
        # #6726: only a case the acceptance covers whole gives it a priority.
        settled = {*settled, *(set(wanted) - {s.case_id for s in brought}), *(s.case_id for s in leaving)}
    taken = _take_priority(target, [cases[s] for s in wanted if s not in settled], born=rules.as_utc(born))
    if taken:
        db.add(_event(target_id, actor, "note", reason=f"Priority {MERGE_PRIORITY_REASON}: {taken}", at=now))
    await mark_merged_scoping(db, wanted)
    from app.services import ctem_case_owner

    # #5460: the survivor's own owner event, read before the merged cases' events join its history.
    kept_owner = await ctem_case_owner.newest_owner_event(db, target_id)
    members = await _members(db, [target_id, *wanted])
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
            _event(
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
        await _cancel_merged_work(db, source, target, now=now, keep_held=actor_kind != "user")
        await db.delete(source)
    target.keys = keys
    target.pinned_issues = pinned
    # #7250: no ticket that is not finished leaves the list, and the last merge event names the finished ones that do.
    target.tickets, gone = split_listed(with_unanswered(tickets, brought_tickets))
    merges[-1].evidence = unlisted_text(gone)
    await db.flush()
    # #6744: an accepted case takes no flaw or device its entry does not cover: the gate decides it on its own.
    left = await _send_back(db, target, leaving, now=now)
    if not_covered is not None:
        not_covered.extend(left)
    # #5460: the moved owner events keep their time, so the newest one may be a merged case's: the survivor
    # re-states its own basis (recomputed over the union when the routing gave the owner), owner unchanged.
    restated = await ctem_case_owner.merged_owner_event(db, target, kept_owner, now=now)
    if restated is not None:
        db.add(restated)
    # #5640: a patch survivor's title names every CVE and the device count it now holds; open decisions follow.
    # #6683: any other title that ends with a device count follows it.
    from app.services.ctem_case_title_count import follow_devices

    await follow_devices(db, target, now=now)
    return target


def _merged_view(source: Any, target: Any) -> Any:
    """*source* as the work cleanup reads it: its id, and only the simulations *target* does not record (#4379).

    A simulation both cases record names the survivor's work too: its items stay.
    """
    from types import SimpleNamespace

    from app.services.ctem_case_delete import case_simulations

    kept = set(case_simulations(target))
    own = [{"ref": sim} for sim in case_simulations(source) if sim not in kept]
    return SimpleNamespace(id=source.id, demo=getattr(source, "demo", False), validations=own, attack_path=None)


async def _cancel_merged_work(
    db: AsyncSession, source: Any, target: Any, *, now: datetime, keep_held: bool
) -> tuple[list[Any], list[Any]]:
    """Cancel the open items and armed timers of *source*, merged into *target* (#4379); answers both lists.

    No decision is counted: a merge is not a close. #5672: a card waiting for a person that names
    *source* in its payload only (a PIR desk draft card: the draft lives in OpenCTI) is handed to
    *target* instead, kept open, so a merge never strands it.
    """
    from app.services.ctem_case_delete import cancel_case_work
    from app.services.work_item_case_decision_fold import PLATFORM_CANCEL_KEY, UPGRADE_REPAIR_VERSION

    names = {"case_id": source.id, "survivor_id": target.id}
    items, timers = await cancel_case_work(
        db,
        _merged_view(source, target),
        item_result=MERGED_ITEM_RESULT.format(**names),
        timer_outcome=MERGED_TIMER_OUTCOME.format(**names),
        now=now,
        keep_held=keep_held,
        survivor_id=target.id,
    )
    # #5572: a merge is the platform's cancel, never a person's (#4312): the card is not read as a hold.
    for item in items:
        payload = dict(getattr(item, "payload", None) or {})
        payload.setdefault(PLATFORM_CANCEL_KEY, UPGRADE_REPAIR_VERSION)
        item.payload = payload
    return items, timers


async def cancel_merged_away_work(db: AsyncSession, *, now: datetime | None = None) -> dict[str, int]:
    """#4379: cancel the open items and armed timers left on cases merged away before the fix; the counts.

    Every case a ``merge`` event names as merged away and that no longer exists has its
    open work cancelled with :data:`MERGED_ITEM_RESULT` (the survivor read from the
    event, a survivor merged in turn followed). An item a run holds is left to its run.
    Idempotent: a second pass finds nothing. The caller commits.
    """
    from types import SimpleNamespace

    now = now or datetime.now(UTC)
    survivors: dict[uuid.UUID, uuid.UUID] = {}
    for row in (await db.execute(_merge_lookup(None))).all():
        try:
            merged_id = uuid.UUID(str(row.from_value))
        except (TypeError, ValueError):
            continue
        survivors.setdefault(merged_id, row.case_id)
    out = {"cases": 0, "items": 0, "timers": 0}
    if not survivors:
        return out
    ids = list(survivors)
    live: set[uuid.UUID] = set()
    for start in range(0, len(ids), 500):
        chunk = ids[start : start + 500]
        live.update((await db.execute(select(CtemCase.id).where(CtemCase.id.in_(chunk)))).scalars())
    for merged_id, survivor_id in survivors.items():
        if merged_id in live:
            continue
        source = SimpleNamespace(id=merged_id, demo=False, validations=None, attack_path=None)
        items, timers = await _cancel_merged_work(
            db, source, SimpleNamespace(id=survivor_id, validations=None, attack_path=None), now=now, keep_held=True
        )
        if items or timers:
            out["cases"] += 1
            out["items"] += len(items)
            out["timers"] += len(timers)
    return out


async def fold_emptied_split_sources(db: AsyncSession, *, now: datetime | None = None) -> dict[str, int]:
    """#5672: fold every open case a manual split emptied before the fix into the case its issues went to.

    An open case whose newest ``split`` event names a live open case, and whose open members are
    none or only signals that joined it after that split (they belong to the fix the split moved),
    is merged into that case (:func:`merge_cases`, reason :data:`SPLIT_FOLD_REASON`): its keys,
    signals, events and tickets move, its PIR desk draft cards follow the survivor. Idempotent: a
    folded case is gone, so a second pass finds nothing. The caller commits.
    """
    now = now or datetime.now(UTC)
    out = {"cases": 0}
    splits: dict[uuid.UUID, CtemCaseEvent] = {}
    query = (
        select(CtemCaseEvent)
        .join(CtemCase, CtemCase.id == CtemCaseEvent.case_id)
        .where(CtemCaseEvent.kind == "split", CtemCase.state.in_(OPEN_STATES), CtemCase.demo.is_(False))
    )
    for event in (await db.execute(query)).scalars():
        held = splits.get(event.case_id)
        if held is None or _utc(event.at) > _utc(held.at):
            splits[event.case_id] = event
    for source_id, split in splits.items():
        try:
            target_id = uuid.UUID(str(split.to_value))
        except (TypeError, ValueError):
            continue
        if target_id == source_id:
            # A folded source's split events moved to the case they name with its history: not a split of it.
            continue
        source, target = await db.get(CtemCase, source_id), await db.get(CtemCase, target_id)
        if source is None or target is None or target.state not in OPEN_STATES or source.state not in OPEN_STATES:
            continue
        if (source.organization_id, source.vertical) != (target.organization_id, target.vertical):
            continue
        open_rows = [r for r in (await _members(db, [source_id]))[source_id] if r.open]
        if open_rows and not await _all_joined_after(db, source_id, open_rows, _utc(split.at)):
            continue
        await merge_cases(
            db,
            organization_id=source.organization_id,
            vertical=source.vertical,
            target_id=target_id,
            source_ids=[source_id],
            actor=SYSTEM_ACTOR,
            reason=SPLIT_FOLD_REASON,
            now=now,
            born=target.created_at,
        )
        out["cases"] += 1
    return out


def _utc(value: datetime | None) -> datetime:
    """*value* in UTC; the earliest time for none, so an undated event never reads as newer (#5672)."""
    return rules.as_utc(value) or datetime.min.replace(tzinfo=UTC)


def signal_joined_clause() -> Any:
    """SQL: the ``signal`` events of a signal that joined its case, never of one it only held (#6729).

    The same reading as ``case_link.signal_joined``. A join leaves ``to_value`` empty, which ``NOT IN``
    alone would drop.
    """
    return and_(
        CtemCaseEvent.kind == "signal",
        or_(CtemCaseEvent.to_value.is_(None), CtemCaseEvent.to_value.not_in(SIGNAL_HELD)),
    )


async def _all_joined_after(db: AsyncSession, case_id: uuid.UUID, rows: list[CtemCaseIssue], after: datetime) -> bool:
    """Whether every row is a ``signal:<id>`` member that joined *case_id* after *after* (#5672)."""
    from app.services.ctem.signals.case_link import SIGNAL_SOURCE

    if any(r.source != SIGNAL_SOURCE for r in rows):
        return False
    wanted = {f"{SIGNAL_SOURCE}:{r.external_id}" for r in rows}
    query = select(CtemCaseEvent).where(
        CtemCaseEvent.case_id == case_id, signal_joined_clause(), CtemCaseEvent.issue.in_(wanted)
    )
    joined = {e.issue for e in (await db.execute(query)).scalars() if _utc(e.at) > after}
    return wanted <= joined


#: #5672: the Redis key that records the boot fold of the cases a manual split emptied ran.
SPLIT_FOLD_MARKER_KEY = "ctem:split-fold-repair:5672"
_SPLIT_FOLD_LOCK_KEY = "ctem-split-fold-repair"


async def run_split_fold_repair() -> dict[str, int]:
    """#5672: :func:`fold_emptied_split_sources` once, at boot, one replica at a time; never raises.

    A Redis marker skips it on the next boots; a marker Redis cannot read only costs a pass that
    finds nothing (the fold is idempotent). The survivors' case events are published after the commit.
    """
    import logging

    from app.core.database import async_session
    from app.core.redis import redis_client
    from app.core.utils import format_exception_message

    logger = logging.getLogger(__name__)
    totals = {"cases": 0}
    try:
        client: Any = None
        try:
            client = await redis_client()
            if await client.exists(SPLIT_FOLD_MARKER_KEY):
                return totals
        except Exception as exc:
            logger.warning("CTEM split fold repair: marker not read (%s)", format_exception_message(exc))
        async with async_session() as lock_db:
            taken = await lock_db.scalar(
                text("SELECT pg_try_advisory_lock(hashtext(:key))"), {"key": _SPLIT_FOLD_LOCK_KEY}
            )
            if not taken:
                return totals
            try:
                async with async_session() as db:
                    totals = await fold_emptied_split_sources(db)
                    await db.commit()
                if client is not None:
                    await client.set(SPLIT_FOLD_MARKER_KEY, datetime.now(UTC).isoformat())
            finally:
                await lock_db.execute(text("SELECT pg_advisory_unlock(hashtext(:key))"), {"key": _SPLIT_FOLD_LOCK_KEY})
        logger.warning("CTEM #5672 split fold repair at upgrade: %s", totals)
    except Exception as exc:
        logger.error("CTEM split fold repair at upgrade not run: %s", format_exception_message(exc))
    return totals


#: #5690: the reason of the note the boot repair writes on a case it gives a priority.
PRIORITY_FILL_REASON = "priority restored from its members and its split history (#5690)"


def _signal_severity(signal: Any) -> str | None:
    """#5690: a signal's severity: its scope gate decision's, else the priority its own KEV / CVSS give."""
    from app.services import ctem_case_loop as loop

    severity, _, _ = loop.severity_of(signal.decision if isinstance(signal.decision, dict) else None)
    if severity:
        return severity
    issue = _own_issue(signal)
    return PRIORITY_SEVERITY[rules.default_priority([issue])] if issue else None


def _own_issue(signal: Any) -> SourceIssue | None:
    """A signal as the default priority policy reads it, from its own KEV, CVSS and EPSS; None when it has none."""
    from app.services.ctem_cases_source import signal_own_facts
    from app.services.ctem_scope_gate import _kev

    evidence = signal.evidence if isinstance(signal.evidence, dict) else {}
    facts = signal_own_facts(evidence, signal.decision)
    kev = _kev(evidence)
    if not kev and facts.get("cvss") is None and facts.get("epss") is None:
        return None
    return SourceIssue(
        source="signal", external_id=str(signal.id), name="", kev=kev, cvss=facts.get("cvss"), epss=facts.get("epss")
    )


async def shown_priority(db: AsyncSession, case: CtemCase) -> str:
    """#6865: the priority the page of a case with no severity shows, as the ticket sync can tell it; ``""`` when not.

    The page computes it on the open issues its reader may see. The sync has no reader: it answers only when every
    open member is a signal that carries its own KEV, CVSS or EPSS, else it does not know and says so.
    """
    from app.models.ctem_signal import CtemSignal

    try:
        async with db.begin_nested():
            rows = [r for r in (await _members(db, [case.id])).get(case.id, []) if r.open]
            signals = (await db.execute(select(CtemSignal).where(CtemSignal.case_id == case.id))).scalars().all()
    except Exception:  # the store never breaks a ticket
        return ""
    issues = {str(s.id): _own_issue(s) for s in signals}
    found = [issues.get(str(r.external_id)) if r.source == "signal" else None for r in rows]
    known = [issue for issue in found if issue is not None]
    return rules.default_priority(known) if known and len(known) == len(found) else ""


async def fill_missing_priority(db: AsyncSession, *, now: datetime | None = None) -> dict[str, int]:
    """#5690: give every open case with no severity the one of its open members or of its split history.

    The severity is the most urgent of: the signals the case holds as open members (their scope gate
    decision, else their own KEV / CVSS), and the live cases whose ``split`` events name it. The SLA is
    the earliest SLA of a split source holding that severity, else the case's creation plus the
    severity's default SLA hours; the due date, when the case has none, that SLA. One ``note`` event per
    case. A case none of them gives a severity is left to the reader's next read. Idempotent: a case
    with a severity is never read again. The caller commits.
    """
    from app.models.ctem_signal import CtemSignal
    from app.services import ctem_case_loop as loop

    now = now or datetime.now(UTC)
    out = {"cases": 0}
    query = select(CtemCase).where(
        CtemCase.severity.is_(None), CtemCase.state.in_(OPEN_STATES), CtemCase.demo.is_(False)
    )
    cases = list((await db.execute(query)).scalars())
    if not cases:
        return out
    ids = [c.id for c in cases]
    members = await _members(db, ids)
    sources: dict[uuid.UUID, list[CtemCase]] = {}
    split_query = (
        select(CtemCaseEvent.to_value, CtemCase)
        .join(CtemCase, CtemCase.id == CtemCaseEvent.case_id)
        .where(CtemCaseEvent.kind == "split", CtemCaseEvent.to_value.in_([str(i) for i in ids]))
    )
    for to_value, source in (await db.execute(split_query)).all():
        held = sources.setdefault(uuid.UUID(str(to_value)), [])
        if source.id != uuid.UUID(str(to_value)) and source not in held:
            held.append(source)
    signal_query = select(CtemSignal).where(CtemSignal.case_id.in_(ids))
    signals: dict[uuid.UUID, list[Any]] = {}
    for signal in (await db.execute(signal_query)).scalars():
        if signal.case_id is not None:
            signals.setdefault(signal.case_id, []).append(signal)
    for case in cases:
        open_signals = {r.external_id for r in members.get(case.id, []) if r.open and r.source == "signal"}
        found = [s for s in (_signal_severity(x) for x in signals.get(case.id, []) if str(x.id) in open_signals) if s]
        found += [s.severity for s in sources.get(case.id, []) if s.severity in loop.DEFAULT_SLA_HOURS]
        if not found:
            continue
        severity = min(found, key=loop.severity_rank)
        sla = _earliest(s.sla_due_at for s in sources.get(case.id, []) if s.severity == severity)
        created = rules.as_utc(case.created_at) or now
        due = sla or created + timedelta(hours=loop.DEFAULT_SLA_HOURS[severity])
        case.severity = severity
        undated = case.due_at is None
        case_due.move_sla(case, due)
        line = f"priority none -> {severity}; SLA none -> {due.isoformat()}"
        if undated:
            line += "; due date set to the SLA"
        db.add(_event(case.id, SYSTEM_ACTOR, "note", reason=f"Priority {PRIORITY_FILL_REASON}: {line}", at=now))
        out["cases"] += 1
    return out


#: #5690: the Redis key that records the boot fill of the open cases with no severity ran.
PRIORITY_FILL_MARKER_KEY = "ctem:priority-fill-repair:5690"
_PRIORITY_FILL_LOCK_KEY = "ctem-priority-fill-repair"


async def run_priority_fill_repair() -> dict[str, int]:
    """#5690: :func:`fill_missing_priority` once, at boot, one replica at a time; never raises.

    A Redis marker skips it on the next boots; a marker Redis cannot read only costs a pass that
    changes nothing it already filled (the fill is idempotent).
    """
    import logging

    from app.core.database import async_session
    from app.core.redis import redis_client
    from app.core.utils import format_exception_message

    logger = logging.getLogger(__name__)
    totals = {"cases": 0}
    try:
        client: Any = None
        try:
            client = await redis_client()
            if await client.exists(PRIORITY_FILL_MARKER_KEY):
                return totals
        except Exception as exc:
            logger.warning("CTEM priority fill repair: marker not read (%s)", format_exception_message(exc))
        async with async_session() as lock_db:
            taken = await lock_db.scalar(
                text("SELECT pg_try_advisory_lock(hashtext(:key))"), {"key": _PRIORITY_FILL_LOCK_KEY}
            )
            if not taken:
                return totals
            try:
                async with async_session() as db:
                    totals = await fill_missing_priority(db)
                    await db.commit()
                if client is not None:
                    await client.set(PRIORITY_FILL_MARKER_KEY, datetime.now(UTC).isoformat())
            finally:
                await lock_db.execute(
                    text("SELECT pg_advisory_unlock(hashtext(:key))"), {"key": _PRIORITY_FILL_LOCK_KEY}
                )
        logger.warning("CTEM #5690 priority fill repair at upgrade: %s", totals)
    except Exception as exc:
        logger.error("CTEM priority fill repair at upgrade not run: %s", format_exception_message(exc))
    return totals


#: #4379: the Redis key that records the boot cleanup of merged-away work ran.
MERGED_WORK_MARKER_KEY = "ctem:merged-work-cleanup:4379"
_MERGED_WORK_LOCK_KEY = "ctem-merged-work-cleanup"


async def run_merged_work_cleanup() -> dict[str, int]:
    """#4379: :func:`cancel_merged_away_work` once, at boot, one replica at a time; never raises.

    A Redis marker skips it on the next boots; a marker Redis cannot read only costs a pass
    that finds nothing (the cleanup is idempotent).
    """
    import logging

    from app.core.database import async_session
    from app.core.redis import redis_client
    from app.core.utils import format_exception_message

    logger = logging.getLogger(__name__)
    totals = {"cases": 0, "items": 0, "timers": 0}
    try:
        client: Any = None
        try:
            client = await redis_client()
            if await client.exists(MERGED_WORK_MARKER_KEY):
                return totals
        except Exception as exc:
            logger.warning("CTEM merged work cleanup: marker not read (%s)", format_exception_message(exc))
        async with async_session() as lock_db:
            taken = await lock_db.scalar(
                text("SELECT pg_try_advisory_lock(hashtext(:key))"), {"key": _MERGED_WORK_LOCK_KEY}
            )
            if not taken:
                return totals
            try:
                async with async_session() as db:
                    totals = await cancel_merged_away_work(db)
                    await db.commit()
                if client is not None:
                    await client.set(MERGED_WORK_MARKER_KEY, datetime.now(UTC).isoformat())
            finally:
                await lock_db.execute(text("SELECT pg_advisory_unlock(hashtext(:key))"), {"key": _MERGED_WORK_LOCK_KEY})
        logger.warning("CTEM #4379 merged work cleanup at upgrade: %s", totals)
    except Exception as exc:
        logger.error("CTEM merged work cleanup at upgrade not run: %s", format_exception_message(exc))
    return totals


async def list_cases(
    db: AsyncSession, *, organization_id: uuid.UUID, vertical: str, include_demo: bool = False
) -> list[tuple[CtemCase, list[CtemCaseIssue]]]:
    """Every case of one vertical with its members; ``ctem_cases_view`` filters it per viewer.

    *include_demo* adds the demo cases (#3475): the list's "Show demo cases" filter only.
    """
    cases = await _scope_cases(db, organization_id, vertical, include_demo=include_demo)
    members = await _members(db, [c.id for c in cases])
    return [(c, members[c.id]) for c in cases]


#: The evidence of the resolutions recompute itself writes: they are not a decision (#1646).
_RECOMPUTE_EVIDENCE = (rules.CLOSED_AT_SOURCE, rules.FIXED_IN_INVENTORY)


def _decided_closures(history: dict[uuid.UUID, list[Any]]) -> dict[uuid.UUID, str]:
    """Per resolved case, the evidence of the decision that resolved it (#1646); absent when recompute did.

    *history* is oldest first: the newest transition to ``resolved`` is the closure in force. A
    resolution a person, an agent or a gate wrote carries its own evidence (a gate answer, a ticket,
    a passing re-test), never the evidence recompute writes.
    """
    out: dict[uuid.UUID, str] = {}
    for case_id, rows in history.items():
        closure = next((r for r in reversed(rows) if r.kind == "state" and r.to_value == "resolved"), None)
        if closure is None or (closure.evidence or "") in _RECOMPUTE_EVIDENCE:
            continue
        out[case_id] = (closure.evidence or closure.reason or "resolved by a decision").strip()[:200]
    return out


async def _recompute_history(db: AsyncSession, cases: list[CtemCase]) -> dict[uuid.UUID, list[Any]]:
    """What :func:`apply_recompute` reads of its cases' history (#6299): the newest ``versions`` record of each
    case, then the transitions to ``resolved`` of the resolved ones, oldest first, as rows.

    It read every event of every case as whole ORM rows (:func:`events_of`) and held them for the pass, 5 to
    9 minutes on ctem.one: 35,206 events, their notes and device snapshots, in the worker's memory.
    """
    out = await latest_versions_of(db, [c.id for c in cases])
    resolved = [c.id for c in cases if c.state == "resolved"]
    if not resolved:
        return out
    event = CtemCaseEvent
    rows = await db.execute(
        select(event.case_id, event.kind, event.to_value, event.evidence, event.reason, event.at)
        .where(event.case_id.in_(resolved), event.kind == "state", event.to_value == "resolved")
        .order_by(event.at.asc())
    )
    for row in rows.all():
        out.setdefault(row.case_id, []).append(row)
    return out


async def events_of(db: AsyncSession, case_ids: list[uuid.UUID]) -> dict[uuid.UUID, list[CtemCaseEvent]]:
    """The history of several cases, oldest first (the loop measures, CTEM-30 #937)."""
    out: dict[uuid.UUID, list[CtemCaseEvent]] = {cid: [] for cid in case_ids}
    if not case_ids:
        return out
    rows = await db.execute(
        select(CtemCaseEvent).where(CtemCaseEvent.case_id.in_(case_ids)).order_by(CtemCaseEvent.at.asc())
    )
    for row in rows.scalars():
        out.setdefault(row.case_id, []).append(row)
    return out


async def measure_events_of(db: AsyncSession, case_ids: list[uuid.UUID]) -> dict[uuid.UUID, list[Any]]:
    """The history the loop measures read (#3164): ``kind``, ``to_value`` and ``at`` per event, oldest first.

    :func:`events_of` with four columns instead of whole rows: the measures never read an
    event's reason, evidence or payload, and loading them for every visible case held the
    measures read at 0.8 s to 1.1 s on ctem.one.
    """
    from types import SimpleNamespace

    out: dict[uuid.UUID, list[Any]] = {cid: [] for cid in case_ids}
    if not case_ids:
        return out
    event = CtemCaseEvent
    rows = await db.execute(
        select(event.case_id, event.kind, event.to_value, event.at)
        .where(event.case_id.in_(case_ids))
        .order_by(event.at.asc())
    )
    for case_id, kind, to_value, at in rows.all():
        out.setdefault(case_id, []).append(SimpleNamespace(case_id=case_id, kind=kind, to_value=to_value, at=at))
    return out


#: Characters of a note read for a case's position (#4152): its opening words name its phase.
POSITION_NOTE_CHARS = 400


async def position_events_of(db: AsyncSession, case_ids: list[uuid.UUID]) -> dict[uuid.UUID, list[Any]]:
    """The history a case's position and origin are read from (#4152), oldest first.

    ``kind``, ``from_value``, ``to_value``, ``reason``, ``actor`` and ``at`` per event, as rows: what
    ``ctem_cases_view.case_position`` and ``ctem_case_delete.origin`` read. :func:`events_of` loads
    whole rows: for every case of a list page and of the overview that was each note's body, each
    evidence and every device snapshot of the ``versions`` records, materialised on the web event
    loop. Those records are left out (:func:`latest_versions_of` reads the newest one where a row
    needs it) and a note is read up to :data:`POSITION_NOTE_CHARS` characters. ``asked_on`` is the evidence of an
    ``evidence_request`` alone: the machine it asks about (#6705), ``None`` on every other event.
    """
    out: dict[uuid.UUID, list[Any]] = {cid: [] for cid in case_ids}
    if not case_ids:
        return out
    from sqlalchemy import case as sql_case
    from sqlalchemy import func

    from app.services.ctem.signals.case_link import COVERED_KIND
    from app.services.ctem_accepted_presence import KIND as LISTED_KIND
    from app.services.ctem_case_version_history import KIND as VERSIONS_KIND

    event = CtemCaseEvent
    reason = sql_case(
        (event.kind == "note", func.substr(event.reason, 1, POSITION_NOTE_CHARS)), else_=event.reason
    ).label("reason")
    asked_on = sql_case((event.kind == "evidence_request", event.evidence), else_=None).label("asked_on")
    rows = await db.execute(
        select(event.case_id, event.kind, event.from_value, event.to_value, reason, event.actor, event.at, asked_on)
        .where(event.case_id.in_(case_ids), event.kind.not_in((VERSIONS_KIND, COVERED_KIND, LISTED_KIND)))
        .order_by(event.at.asc())
    )
    for row in rows.all():
        out.setdefault(row.case_id, []).append(row)
    return out


async def latest_versions_of(db: AsyncSession, case_ids: list[uuid.UUID]) -> dict[uuid.UUID, list[Any]]:
    """The newest ``versions`` record of each case (#4152): ``kind``, ``at`` and ``evidence``, as rows.

    What ``ctem_case_version_history.with_asset_count`` reads for a case whose issues count no
    asset: one record a case, never its whole history.
    """
    out: dict[uuid.UUID, list[Any]] = {cid: [] for cid in case_ids}
    if not case_ids:
        return out
    from sqlalchemy import and_, func

    from app.services.ctem_case_version_history import KIND as VERSIONS_KIND

    event = CtemCaseEvent
    newest = (
        select(event.case_id.label("case_id"), func.max(event.at).label("at"))
        .where(event.case_id.in_(case_ids), event.kind == VERSIONS_KIND)
        .group_by(event.case_id)
        .subquery()
    )
    rows = await db.execute(
        select(event.case_id, event.kind, event.at, event.evidence)
        .join(newest, and_(event.case_id == newest.c.case_id, event.at == newest.c.at))
        .where(event.kind == VERSIONS_KIND)
    )
    for row in rows.all():
        out.setdefault(row.case_id, []).append(row)
    return out


async def accepted_control_events(
    db: AsyncSession, *, organization_id: uuid.UUID, keys: Iterable[str]
) -> list[CtemCaseEvent]:
    """The ``accepted_control`` events of the organization's cases on *keys* (#4384), oldest first.

    A simulation that validates no open case (a copy or a re-run after the case resolved)
    still honours a control a case accepted as unmet on the same asset and technique.
    """
    wanted = sorted({str(k) for k in keys if str(k).strip()})
    if not wanted:
        return []
    rows = await db.execute(
        select(CtemCaseEvent)
        .join(CtemCase, CtemCase.id == CtemCaseEvent.case_id)
        .where(
            CtemCase.organization_id == organization_id,
            CtemCase.demo.is_(False),
            CtemCaseEvent.kind == "accepted_control",
            CtemCaseEvent.from_value.in_(wanted),
        )
        .order_by(CtemCaseEvent.at.asc())
    )
    return list(rows.scalars())


async def case_ids_with_prefix(
    db: AsyncSession, prefix: str, *, organization_id: uuid.UUID, limit: int = 2
) -> list[uuid.UUID]:
    """The ids of the organization's cases that start with *prefix* (#2103), at most *limit*.

    *prefix* is hex with optional dashes, at least eight characters
    (``organization_asset_store.id_prefix``); anything else matches nothing.
    Two answers mean the prefix is ambiguous.
    """
    from app.services.inventory.asset_store import id_prefix

    text = id_prefix(prefix)
    if text is None:
        return []
    rows = await db.execute(
        select(CtemCase.id)
        .where(CtemCase.organization_id == organization_id, cast(CtemCase.id, String).like(f"{text}%"))
        .order_by(CtemCase.id)
        .limit(max(1, limit))
    )
    return list(rows.scalars())


async def case_ids_for_validation_ref(
    db: AsyncSession,
    *,
    organization_id: uuid.UUID,
    provider: str,
    ref: str,
    limit: int = 5,
    include_closed: bool = False,
) -> list[uuid.UUID]:
    """The open cases whose validations name *ref* from *provider* (#2393), at most *limit*.

    The detection desk finds the case a simulation validates by the simulation id the
    loop recorded with ``record_ctem_case_validation``. The JSON list is read in Python:
    a case holds a handful of validations and the open cases of one organization are few.

    *include_closed* (#4819): when no open case names the ref, the closed ones are read too,
    because the loop usually resolves a case on a ``not_exposed`` result before the desk run
    reaches its gaps. Open matches always win; among closed matches the most recently closed
    answers alone, and several closed at the same instant are all returned (never guessed).
    """
    wanted_provider, wanted_ref = (provider or "").strip(), (ref or "").strip()
    if not wanted_provider or not wanted_ref:
        return []
    states = (*OPEN_STATES, *CLOSED_STATES) if include_closed else OPEN_STATES
    rows = await db.execute(
        select(CtemCase.id, CtemCase.validations, CtemCase.demo, CtemCase.state, CtemCase.state_since).where(
            CtemCase.organization_id == organization_id,
            CtemCase.state.in_(states),
            # A staged demo is never matched; a copy gone live (#3528) is, as in production.
            or_(CtemCase.demo.is_(False), CtemCase.demo_live.is_(True)),
        )
    )
    found: list[uuid.UUID] = []
    copies: list[uuid.UUID] = []
    closed: list[tuple[datetime, uuid.UUID]] = []
    closed_copies: list[tuple[datetime, uuid.UUID]] = []
    for case_id, validations, demo, state, since in rows.all():
        if not any(
            isinstance(v, dict) and v.get("provider") == wanted_provider and v.get("ref") == wanted_ref
            for v in validations or []
        ):
            continue
        if state in CLOSED_STATES:
            (closed_copies if demo else closed).append((since, case_id))
        else:
            (copies if demo else found).append(case_id)
    # A copy reset to mobilize keeps its source's validations: a ref both name is the source's
    # simulation, so a production case wins; a live copy answers only a ref no production case names.
    opened = found or copies
    if opened or not include_closed:
        return opened[: max(1, limit)]
    shut = closed or closed_copies
    if not shut:
        return []
    latest = max(since for since, _case_id in shut)
    return [case_id for since, case_id in shut if since == latest][: max(1, limit)]


@dataclass(frozen=True)
class MergedCase:
    """Where a merged-away case went (#2289): the survivor, when and by whom."""

    case_id: uuid.UUID
    survivor_id: uuid.UUID
    at: datetime
    actor: str

    def answer(self) -> str:
        """What a case tool answers for the merged id."""
        return (
            f"Case {self.case_id} was merged into {self.survivor_id} at {self.at.isoformat()} "
            f"by {self.actor}; read the survivor."
        )


def _merge_lookup(organization_id: uuid.UUID | None) -> Any:
    """The ``merge`` events, newest first, of *organization_id* (every organization when ``None``).

    Served by the partial index ``ix_ctem_case_events_merged_from`` (``from_value`` of the
    ``merge`` rows). The merged case's history moves with each merge, so the survivor
    named is the case that holds the event now: a survivor merged in turn is followed.
    """
    query = select(CtemCaseEvent.from_value, CtemCaseEvent.case_id, CtemCaseEvent.at, CtemCaseEvent.actor).where(
        CtemCaseEvent.kind == "merge"
    )
    if organization_id is not None:
        query = query.join(CtemCase, CtemCase.id == CtemCaseEvent.case_id).where(
            CtemCase.organization_id == organization_id
        )
    return query.order_by(CtemCaseEvent.at.desc())


async def merged_into(db: AsyncSession, case_id: uuid.UUID, *, organization_id: uuid.UUID | None) -> MergedCase | None:
    """The survivor *case_id* was merged into (#2289), ``None`` for a case never merged away.

    A case id is unique across organizations, so a run that only knows the id (a
    queued ``ctem_case.opened`` run) passes ``organization_id=None``.
    """
    row = (
        await db.execute(_merge_lookup(organization_id).where(CtemCaseEvent.from_value == str(case_id)).limit(1))
    ).first()
    if row is None:
        return None
    return MergedCase(case_id=case_id, survivor_id=row.case_id, at=row.at, actor=row.actor)


async def merged_with_prefix(
    db: AsyncSession, prefix: str, *, organization_id: uuid.UUID, limit: int = 2
) -> list[MergedCase]:
    """The merged-away cases whose id starts with *prefix* (#2289), one per merged id, at most *limit*."""
    from app.services.inventory.asset_store import id_prefix

    text = id_prefix(prefix)
    if text is None:
        return []
    rows = await db.execute(_merge_lookup(organization_id).where(CtemCaseEvent.from_value.like(f"{text}%")))
    out: dict[str, MergedCase] = {}
    for row in rows:
        merged_id = row.from_value
        if merged_id in out:
            continue
        try:
            case_id = uuid.UUID(merged_id)
        except (TypeError, ValueError):
            continue
        out[merged_id] = MergedCase(case_id=case_id, survivor_id=row.case_id, at=row.at, actor=row.actor)
        if len(out) >= max(1, limit):
            break
    return list(out.values())


#: How long a write of one case waits for its row while another transaction holds it (#2517).
#: Without it a ``FOR UPDATE`` waits the connection's whole ``statement_timeout`` (30 s).
CASE_LOCK_TIMEOUT = "5s"


def is_lock_wait(exc: BaseException) -> bool:
    """A PostgreSQL lock or statement timeout (``55P03`` lock_not_available, ``57014`` query_canceled), or a
    deadlock PostgreSQL broke (``40P01``, #7243): its transaction was rolled back whole and can be made again.

    Reads the SQLAlchemy wrapper, the driver error it carries and that error's cause,
    so an asyncpg ``LockNotAvailableError`` or ``QueryCanceledError`` is found whichever
    layer raised it.
    """
    seen: list[BaseException] = []
    current: BaseException | None = exc
    while current is not None and current not in seen and len(seen) < 5:
        seen.append(current)
        code = getattr(current, "sqlstate", None) or getattr(current, "pgcode", None)
        name = type(current).__name__
        if code in {"55P03", "57014", "40P01"} or "LockNotAvailable" in name or "QueryCanceled" in name:
            return True
        current = getattr(current, "orig", None) or current.__cause__
    return False


#: The retry delay a Busy answer gives when the source recompute is running (#4592).
RECOMPUTE_RETRY_SECONDS = 30


def busy_answer(case_id: object, *, recompute: bool = False) -> str:
    """What a write of a case answers when another transaction held its row past :data:`CASE_LOCK_TIMEOUT`.

    *recompute*: the source recompute of the cases is running (#4592), so the answer names it and
    gives a delay it can keep; otherwise the holder is unknown and the answer stays generic.
    """
    if recompute:
        return (
            f"Busy: case {case_id} is being written by the scheduled case recompute; nothing was changed. "
            f"Retry this call in about {RECOMPUTE_RETRY_SECONDS} seconds."
        )
    return (
        f"Busy: case {case_id} is being written by another process; nothing was changed. "
        "Retry this call in a few seconds."
    )


async def busy_answer_now(case_id: object) -> str:
    """:func:`busy_answer`, naming the source recompute when one holds its lock now (#4592)."""
    from app.services.ctem_cases_refresh import recompute_running

    return busy_answer(case_id, recompute=await recompute_running())


async def locked_cases(
    db: AsyncSession, case_ids: Iterable[uuid.UUID], *, organization_id: uuid.UUID, vertical: str
) -> dict[uuid.UUID, CtemCase]:
    """The named cases of one vertical, locked until the caller's transaction ends and read again (#7243).

    For a write of several cases: the lists written back whole (``keys``, ``pinned_issues``, ``tickets``) come
    from what the last writer committed. The rows are locked in id order, so two such writes never wait for each
    other in a circle. A case that is gone, or of another organization or vertical, is absent from the answer.
    A change of this session not flushed yet is written first by the autoflush, never overwritten.

    The wait is bounded as in :func:`get_case`, for this read alone: a sweep folds inside a longer transaction,
    whose later waits (``ctem_case_loop.hold_key_lock``) keep the limit they had.
    """
    query = (
        select(CtemCase)
        .where(
            CtemCase.id.in_(set(case_ids)),
            CtemCase.organization_id == organization_id,
            CtemCase.vertical == vertical,
            CtemCase.demo.is_(False),
        )
        .order_by(CtemCase.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    before = await _lock_wait(db)
    await _bound_case_lock_wait(db)
    cases = {c.id: c for c in (await db.execute(query)).scalars()}
    if before is not None:  # a failed wait needs none of this: its rollback puts the setting back
        await db.execute(text("SELECT set_config('lock_timeout', :timeout, true)"), {"timeout": before})
    return cases


async def _lock_wait(db: AsyncSession) -> str | None:
    """The lock timeout in force in this transaction; ``None`` off PostgreSQL."""
    bind = getattr(db, "bind", None)
    if getattr(getattr(bind, "dialect", None), "name", None) != "postgresql":
        return None
    return str(await db.scalar(text("SELECT current_setting('lock_timeout')")))


async def _bound_case_lock_wait(db: AsyncSession) -> None:
    """Fail a case row lock after :data:`CASE_LOCK_TIMEOUT` (SQLSTATE 55P03) instead of the 30 s statement timeout."""
    bind = getattr(db, "bind", None)
    if getattr(getattr(bind, "dialect", None), "name", None) == "postgresql":
        await db.execute(text("SELECT set_config('lock_timeout', :timeout, true)"), {"timeout": CASE_LOCK_TIMEOUT})


async def get_case(
    db: AsyncSession, case_id: uuid.UUID, *, organization_id: uuid.UUID, for_update: bool = False
) -> tuple[CtemCase, list[CtemCaseIssue], list[CtemCaseEvent]] | None:
    """One case with its members and history; the caller hydrates it for one viewer.

    *for_update* (#2373) locks the case row until the caller's transaction ends:
    every write path reads the case this way, so two concurrent writes of one
    case run one after the other and the second reads the state and the history
    the first committed (a gate decision recorded once, a state event from the
    state it really left). The history is read after the lock, so it is the
    committed one. The wait for the lock is bounded by :data:`CASE_LOCK_TIMEOUT`
    (#2517): a holder past it raises a lock wait (:func:`is_lock_wait`), which
    the write paths answer with :func:`busy_answer`.
    """
    query = select(CtemCase).where(CtemCase.id == case_id, CtemCase.organization_id == organization_id)
    if for_update:
        await _bound_case_lock_wait(db)
        query = query.with_for_update().execution_options(populate_existing=True)
    case = (await db.execute(query)).scalar_one_or_none()
    if case is None:
        return None
    issues = list((await db.execute(select(CtemCaseIssue).where(CtemCaseIssue.case_id == case.id))).scalars())
    events = list(
        (
            await db.execute(
                select(CtemCaseEvent)
                .where(CtemCaseEvent.case_id == case.id)
                # The id settles entries of one instant (#6473), so chained history pages serve each once.
                .order_by(CtemCaseEvent.at.desc(), CtemCaseEvent.id.desc())
            )
        ).scalars()
    )
    return case, issues, events
