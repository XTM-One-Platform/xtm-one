# SPDX-License-Identifier: Apache-2.0

"""#6828: move out of each case, once at upgrade, the findings the scoped join put there that have a case of their own.

From #6400 to #6828 the scoped join (:mod:`app.services.ctem_scoped_join`) added a coverage gap or a decayed
control to an open control or coverage case of the same primary asset or asset group, also when its key named
another fix: possible duplicate devices on an antivirus setting of other machines. The join is fixed for new
signals; this repair moves the members already stored.

A member is moved only when the platform's own record says the join put it there and nothing contradicts it
(:func:`joined_elsewhere`):

- its signal's decision carries ``joined_case`` with the reason code of the scoped join, on this very case;
- its key names a fix (:func:`~app.services.ctem_scoped_join.scoped_path` is false) the case does not hold;
- it is an open issue, not pinned, no other signal folded into it, and nobody but the platform wrote about it in
  the case's history: a member a person or an agent added, moved, closed or reopened stays.

The signal then goes through ``ctem_case_loop.open_from_signal``, as a new one: it joins the open case of its fix,
or opens it. One ``note`` on each of the two cases says what moved, and the history stays as it was.

The join also gave the case the urgency of the finding. On an open case the severity and the SLA are put back to
what the members that stay ask for, each only when a moved finding alone explains the value held today
(:func:`put_back`). The due date is a person's and is never read.

Which cases are read (:data:`PROVEN_KINDS`): the open ones, and the closed ones whose fix was proven, since the
proof of the control says nothing about a finding still open on it: nobody would ever be asked about it. A case
accepted as a risk, dismissed or closed by a decision is left as it is: a person answered for all it held. An open
case every open member of which would leave is kept whole: a case is never emptied here.

:func:`run_upgrade_repair` runs it once per :data:`UPGRADE_REPAIR_VERSION`, on one replica, dry run first, one
case per transaction. Idempotent: a moved finding no longer carries the record.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import Iterable, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from sqlalchemy import String, and_, cast, or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.utils import format_exception_message
from app.models.ctem_case import OPEN_STATES, CtemCase, CtemCaseEvent, CtemCaseIssue
from app.models.ctem_signal import CtemSignal

if TYPE_CHECKING:
    from app.services.ctem_case_loop import PendingEvents

logger = logging.getLogger(__name__)

#: The resolutions that prove the fix of a closed case, and so say nothing about a finding of another fix.
PROVEN_KINDS: tuple[str, ...] = ("fixed", "mitigated")
#: The notes of the two cases a finding moved between.
MOVED_OUT = "moved out (#6828): {count} finding(s) whose own fix is {key}, not this case's"
MOVED_IN = "moved in (#6828): {count} finding(s) of this fix that case {case_id} held for another one"
#: The start of every note that gives a case a priority (a merge, the #5690 fill, a wider exposure).
_PRIORITY_NOTE = "Priority "
PUT_BACK = "put back: a finding of another fix had raised it (#6828)"

UPGRADE_REPAIR_VERSION = "6828"
#: The Redis key that records the boot repair ran for :data:`UPGRADE_REPAIR_VERSION`.
UPGRADE_MARKER_KEY = f"ctem:scoped-join-repair:{UPGRADE_REPAIR_VERSION}"
_UPGRADE_LOCK_KEY = "ctem-scoped-join-repair"
#: Passes over the cases of one organization, and the pause between two: opening a case waits for the
#: per-minute budget of the vertical (``ctem_case_opening.take_opening_token``).
MAX_PASSES = 10
PASS_PAUSE_SECONDS = 60.0

_COUNTS: tuple[str, ...] = ("cases", "moved", "put_back", "kept_whole", "waiting", "failed")


def _member(signal_id: Any) -> str:
    return f"signal:{signal_id}"


def _decision(signal: Any) -> dict[str, Any]:
    decision = getattr(signal, "decision", None)
    return decision if isinstance(decision, dict) else {}


def other_fix(signal: Any, case: Any) -> str | None:
    """The key of *signal*'s own fix when the scoped join put it on *case*, which does not hold that fix (pure)."""
    from app.services.ctem_case_loop import canonical_key, fix_of
    from app.services.ctem_scoped_join import JOINED_SCOPED_CASE_CODE, scoped_path

    joined = _decision(signal).get("joined_case")
    if not isinstance(joined, dict) or joined.get("reason_code") != JOINED_SCOPED_CASE_CODE:
        return None
    params = joined.get("reason_params")
    if not isinstance(params, dict) or params.get("case_id") != str(case.id) or scoped_path(signal):
        return None
    fix = fix_of(signal)
    held = {canonical_key(str(k)) for k in case.keys or []}
    return None if held & {canonical_key(k) for k in (fix.key, *fix.aliases)} else fix.key


def joined_elsewhere(
    case: Any, signals: Iterable[Any], issues: Mapping[str, Any], written_by_someone: set[str]
) -> list[tuple[Any, str]]:
    """The signals of *case* to move out, each with the key of its own fix (pure).

    *issues* are the case's issue rows by member id (``signal:<id>``); *written_by_someone* the member ids its
    history names in a line the platform did not write.
    """
    from app.services.ctem_case_issue_fold import FOLDED_INTO

    signals = list(signals)
    stays = {*(case.pinned_issues or []), *written_by_someone, *(_decision(s).get(FOLDED_INTO) for s in signals)}
    found: list[tuple[Any, str]] = []
    for signal in signals:
        issue = issues.get(_member(signal.id))
        if issue is None or not issue.open or _member(signal.id) in stays:
            continue
        key = other_fix(signal, case)
        if key is not None:
            found.append((signal, key))
    return found


def _asked(asks: Iterable[Mapping[str, Any]], joined_at: Mapping[str, datetime]) -> tuple[list[str], list[datetime]]:
    """The severities and the SLA dates the decisions *asks* (``{member id: decision}`` items) gave a case (pure)."""
    from app.services.ctem_case_loop import severity_of

    severities: list[str] = []
    dues: list[datetime] = []
    for ask in asks:
        severity, hours, _ = severity_of(ask["decision"])
        if severity:
            severities.append(severity)
        at = joined_at.get(ask["member"])
        if hours and at is not None:
            dues.append(at + timedelta(hours=hours))
    return severities, dues


def put_back(
    case: Any,
    moved: Sequence[Mapping[str, Any]],
    kept: Sequence[Mapping[str, Any]],
    joined_at: Mapping[str, datetime],
    notes: Iterable[str],
    *,
    now: datetime,
) -> list[str]:
    """Give *case* the severity and SLA the members that stay ask for; the lines of its note, empty when none changed.

    *moved* and *kept* are ``{"member", "decision"}`` of the signals that leave and stay, *joined_at* when each
    joined, *notes* the reasons of the case's priority notes. A value changes only when a moved finding gave it:

    - the SLA is the instant a moved finding joined plus the hours its decision gave, and no kept signal gives it;
    - the severity is the most urgent of the moved findings, no kept signal asks for it, and no note of the case
      says another rule gave it.

    It never becomes more urgent, and stays when no member that stays gives a value to go back to.
    """
    from app.services import ctem_case_due as case_due
    from app.services import ctem_cases as rules
    from app.services.ctem_case_loop import severity_rank

    notes = list(notes)
    gave, gave_dues = _asked(moved, joined_at)
    ask, ask_dues = _asked(kept, joined_at)
    lines: list[str] = []
    held = case.severity
    if held in gave and ask and not any(f"-> {held}" in n for n in notes):
        severity = min(ask, key=severity_rank)
        if severity_rank(severity) > severity_rank(held):
            lines.append(f"priority {held} -> {severity}")
            case.severity = severity
    sla = rules.as_utc(case.sla_due_at)
    if sla is not None and sla in gave_dues and ask_dues and min(ask_dues) > sla:
        due = min(ask_dues)
        lines.append(f"SLA {sla.isoformat()} -> {due.isoformat()}")
        # The due date goes back with it, and a breach of the moved finding's date is cleared (#6869).
        case_due.move_sla(case, due)
    return lines


async def repair_case(
    db: AsyncSession,
    case_id: uuid.UUID,
    *,
    dry_run: bool = True,
    events: PendingEvents | None = None,
    now: datetime | None = None,
) -> dict[str, int]:
    """Move out of one case the findings the scoped join put there that have another fix; dry run unless told.

    Answers ``cases`` (1 when a finding leaves), ``moved``, ``put_back`` (1 when the severity or the SLA was),
    ``kept_whole`` (1 when every open member would leave: nothing moves) and ``waiting`` (findings left on the case
    because no case can open now). A dry run answers what would move, without the urgency. The caller commits,
    then publishes *events*.
    """
    from app.services import ctem_case_loop as loop
    from app.services.ctem.core.system_actor import SYSTEM_ACTOR
    from app.services.ctem.signals import case_link
    from app.services.ctem_case_scoping_origin import event_time

    now = now or datetime.now(UTC)
    out = dict.fromkeys(_COUNTS, 0)
    case = await db.get(CtemCase, case_id) if dry_run else await loop.locked_case(db, case_id)
    if case is None:
        return out
    held = select(CtemSignal).where(CtemSignal.case_id == case_id).order_by(CtemSignal.first_seen_at, CtemSignal.id)
    signals = list(await db.scalars(held))
    issues = {
        f"{i.source}:{i.external_id}": i
        for i in await db.scalars(select(CtemCaseIssue).where(CtemCaseIssue.case_id == case_id))
    }
    history = list(await db.scalars(select(CtemCaseEvent).where(CtemCaseEvent.case_id == case_id)))
    someone = {str(e.issue) for e in history if e.issue and e.actor != SYSTEM_ACTOR}
    leaving = joined_elsewhere(case, signals, issues, someone)
    if not leaving:
        return out
    is_open = case.state in OPEN_STATES
    if is_open and {m for m, i in issues.items() if i.open} <= {_member(s.id) for s, _key in leaving}:
        out["kept_whole"] = 1
        logger.info("CTEM #6828 repair: case %s kept whole, every open member would leave", case_id)
        return out
    out["cases"] = 1
    if dry_run:
        out["moved"] = len(leaving)
        return out

    # What each signal asked of the case, read before it moves: its next case may decide it again.
    asks = {_member(s.id): {"member": _member(s.id), "decision": dict(_decision(s))} for s in signals}
    gone: dict[tuple[str, uuid.UUID | None], list[str]] = {}
    for signal, key in leaving:
        member = _member(signal.id)
        async with db.begin_nested() as step:
            await db.delete(issues[member])
            signal.case_id = None
            signal.state = "confirmed"
            signal.decision = {k: v for k, v in _decision(signal).items() if k != "joined_case"}
            await db.flush()
            target = await loop.open_from_signal(db, signal, vertical=case.vertical, events=events, now=now)
            waits = target is None and signal.state == "confirmed"
            if waits:
                # Case opening is paused, or its budget for this minute is spent: the finding stays where it is.
                await step.rollback()
        if waits:
            out["waiting"] += 1
            continue
        gone.setdefault((key, target.id if target is not None else None), []).append(member)
    await db.refresh(case)
    moved = [m for members in gone.values() for m in members]
    out["moved"] = len(moved)
    if not moved:
        out["cases"] = 0
        return out
    for (key, target_id), members in gone.items():
        where = f": to case {target_id}" if target_id is not None else ": held by the rules of that fix, no case"
        db.add(_note(case_id, MOVED_OUT.format(count=len(members), key=key) + where, members, now))
        if target_id is not None:
            db.add(_note(target_id, MOVED_IN.format(count=len(members), case_id=case_id), members, now))
    if is_open and all(member.startswith("signal:") for member in issues):
        # An issue a source listed gives the case an urgency no signal explains: such a case keeps its own.
        joined_at = {str(e.issue): event_time(e) for e in sorted(history, key=event_time) if case_link.signal_joined(e)}
        lines = put_back(
            case,
            [asks[m] for m in moved],
            [a for m, a in asks.items() if m not in set(moved)],
            joined_at,
            [e.reason or "" for e in history if e.kind == "note" and (e.reason or "").startswith(_PRIORITY_NOTE)],
            now=now,
        )
        if lines:
            out["put_back"] = 1
            db.add(_note(case_id, f"{_PRIORITY_NOTE}{PUT_BACK}: {'; '.join(lines)}", [], now))
    if is_open:
        from app.services.ctem_case_title_count import follow_devices

        await follow_devices(db, case, now=now)
    if events is not None:
        events.verticals.add(case.vertical)
        events.frame(case, "note", now)
    await db.flush()
    return out


def _note(case_id: uuid.UUID, reason: str, members: list[str], now: datetime) -> CtemCaseEvent:
    from app.services.ctem.core.system_actor import SYSTEM_ACTOR

    return CtemCaseEvent(
        case_id=case_id,
        actor=SYSTEM_ACTOR,
        kind="note",
        at=now,
        reason=reason[:1000],
        evidence=", ".join(members)[:4000] or None,
    )


async def cases_to_read(db: AsyncSession, organization_id: uuid.UUID) -> list[uuid.UUID]:
    """The cases of *organization_id* that hold a signal the scoped join put there, open or closed on a proof."""
    from app.services.ctem_scoped_join import JOINED_SCOPED_CASE_CODE, SCOPED_JOIN_PATHS

    query = (
        select(CtemCase.id)
        .join(CtemSignal, CtemSignal.case_id == CtemCase.id)
        .where(
            CtemCase.organization_id == organization_id,
            CtemCase.demo.is_(False),
            or_(
                CtemCase.state.in_((*OPEN_STATES, "mitigated_watching")),
                and_(CtemCase.state == "resolved", CtemCase.resolution_kind.in_(PROVEN_KINDS)),
            ),
            CtemSignal.trigger_path.in_(sorted(SCOPED_JOIN_PATHS)),
            cast(CtemSignal.decision, String).contains(JOINED_SCOPED_CASE_CODE, autoescape=True),
        )
        .distinct()
    )
    return sorted(await db.scalars(query), key=str)


async def repair_organization(
    organization_id: uuid.UUID, *, sessions: Any, dry_run: bool = True, now: datetime | None = None
) -> dict[str, int]:
    """:func:`repair_case` over the cases of *organization_id*, one transaction and one publication per case.

    A case that fails is counted ``failed`` and left as it was; the next ones are read.
    """
    from app.services import ctem_case_loop as loop

    totals = dict.fromkeys(_COUNTS, 0)
    async with sessions() as db:
        case_ids = await cases_to_read(db, organization_id)
    for case_id in case_ids:
        events = loop.PendingEvents()
        try:
            async with sessions() as db:
                out = await repair_case(db, case_id, dry_run=dry_run, events=events, now=now)
                if not dry_run:
                    await db.commit()
        except Exception as exc:
            totals["failed"] += 1
            logger.error("CTEM #6828 repair of case %s failed: %s", case_id, format_exception_message(exc))
            continue
        if not dry_run:
            await loop.publish_pending(events)
        for name in _COUNTS:
            totals[name] += out[name]
    logger.info(
        "CTEM #6828 scoped join repair%s on organization %s: %s",
        " (dry run)" if dry_run else "",
        organization_id,
        totals,
    )
    return totals


async def _upgrade_done() -> bool:
    try:
        from app.core.redis import redis_client

        client: Any = await redis_client()
        return bool(await client.exists(UPGRADE_MARKER_KEY))
    except Exception as exc:
        # An unread marker only costs a pass that moves nothing it already moved.
        logger.warning("CTEM #6828 repair: marker not read (%s)", format_exception_message(exc))
        return False


async def _mark_upgrade_done() -> None:
    try:
        from app.core.redis import redis_client

        client: Any = await redis_client()
        await client.set(UPGRADE_MARKER_KEY, datetime.now(UTC).isoformat())
    except Exception as exc:
        logger.warning("CTEM #6828 repair: marker not written (%s)", format_exception_message(exc))


async def run_upgrade_repair() -> dict[str, int]:
    """:func:`repair_organization` for every organization, once per repair version, one replica at a time. Never raises.

    A finding whose case cannot open yet waits for the next pass, :data:`MAX_PASSES` at most, and no longer once a
    whole new minute moved nothing (case opening is paused). The marker is written only once no finding waits and
    nothing failed, so the next start goes on otherwise.
    """
    from app.core.database import maintenance_session as async_session
    from app.models.organization import Organization

    totals = dict.fromkeys(_COUNTS, 0)
    try:
        if await _upgrade_done():
            return totals
        async with async_session() as lock_db:
            taken = await lock_db.scalar(
                text("SELECT pg_try_advisory_lock(hashtext(:key))"), {"key": _UPGRADE_LOCK_KEY}
            )
            if not taken:
                return totals
            try:
                org_ids = list(await lock_db.scalars(select(Organization.id)))
                unfinished = 0
                for org_id in org_ids:
                    try:
                        await repair_organization(org_id, sessions=async_session, dry_run=True)
                        for attempt in range(MAX_PASSES):
                            if attempt:
                                await asyncio.sleep(PASS_PAUSE_SECONDS)
                            out = await repair_organization(org_id, sessions=async_session, dry_run=False)
                            for name in ("cases", "moved", "put_back"):
                                totals[name] += out[name]
                            if not out["waiting"] or (attempt and not out["moved"]):
                                break
                        for name in ("kept_whole", "waiting", "failed"):
                            totals[name] += out[name]
                        unfinished += int(out["waiting"] + out["failed"] > 0)
                    except Exception as exc:
                        unfinished += 1
                        logger.error(
                            "CTEM #6828 scoped join repair failed on organization %s: %s",
                            org_id,
                            format_exception_message(exc),
                        )
                if not unfinished:
                    await _mark_upgrade_done()
            finally:
                await lock_db.execute(text("SELECT pg_advisory_unlock(hashtext(:key))"), {"key": _UPGRADE_LOCK_KEY})
        logger.info("CTEM #6828 scoped join repair at upgrade: %s", totals)
    except Exception as exc:
        logger.error("CTEM #6828 scoped join repair at upgrade not run: %s", format_exception_message(exc))
    return totals
