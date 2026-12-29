# SPDX-License-Identifier: Apache-2.0

"""When everything an accepted risk covers is proven fixed: its case resolves, the entry ends (#6841).

The closes that resolve an open case (a source close, the source recompute, a conclusive check, a covered blind spot,
the unaffected pass) ask this module before they resolve a case accepted as a risk. The proof is theirs, never less,
and three things more are asked (:func:`left_open`, :func:`unproven_closes`):

- nothing the entry covers is still open at its source: the case's own findings, and the signals the entry holds off
  every case. A held finding (``exposure_finding_holds``: a silent device) is open;
- each closed member was closed by a proof: its source, the version the inventory runs. An archived asset, a rescope,
  a stale device or a person's close is none;
- a read that fails holds the case: an acceptance never ends on doubt.

The entry then ends with the reason :data:`FIXED`, in the same transaction. :func:`close_fixed_acceptances` reads the
state as it is, so it also finds the cases whose members closed before, and those that reached their end date and went
back to ``new`` with nothing open.

The same flaw may come back before the end date the person gave (a source that lists nothing for a day). The entry is
then restored as it was, with no card (:func:`restore`, :func:`restore_for`), unless the signal brings a fact the
person did not know (``ctem_accepted_risks.weighs``), someone else ended it, or the case moved since.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import Select, String, and_, cast, or_, select, true
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ctem_accepted_risk import CtemAcceptedRisk
from app.models.ctem_case import CtemCase, CtemCaseEvent, CtemCaseIssue
from app.models.ctem_signal import CtemSignal

if TYPE_CHECKING:
    from app.services.ctem_accepted_risks import Reading
    from app.services.ctem_sweep_round import PassRun

logger = logging.getLogger(__name__)

ACCEPTED = "accepted_risk"
#: How the reason of an entry the system ended on a proof starts.
FIXED = "fixed"
#: The reason of the state event ``ctem_cases_store.expire_acceptances`` writes.
EXPIRED = "accepted risk expired"
#: The history line of a case put back under its accepted risk.
RESTORED = "accepted again: the flaw came back before the end date, with nothing new"
#: What the re-scan entry of a case the sweep resolved says.
SWEPT = "closed at source: nothing the accepted risk covers is open"
#: The cases one statement of the sweep reads.
PASS_BATCH = 200


# ── the proof ───────────────────────────────────────────────────────────


async def newest_entry(db: AsyncSession, case_id: uuid.UUID) -> CtemAcceptedRisk | None:
    """The last entry written for a case, ended or not."""
    risk = CtemAcceptedRisk
    query = select(risk).where(risk.case_id == case_id).order_by(risk.created_at.desc(), risk.id.desc()).limit(1)
    return (await db.execute(query)).scalars().first()


#: The states of :func:`source_states`, the one that wins first, and those with nothing left to decide.
_WORST = ("open", "ended", "fixed")
_SETTLED = ("ended", "fixed")


async def source_states(db: AsyncSession, signals: Sequence[CtemSignal], case: Any = None) -> dict[uuid.UUID, str]:
    """``open``, ``fixed`` or ``ended`` for each of *signals* (one organization) that has an exposure finding.

    #6858: ``ended``: its source ignored or deleted it, which proves no fix.

    A finding is judged on the current record of its device (``exposure_replaced_records``). One its source closed
    after it was last listed is fixed: a source close marks the signal before the finding is written.
    """
    from app.models.exposure_finding import UNFIXED_STATES
    from app.models.exposure_finding import ExposureFinding as F
    from app.services.ctem.assets.signal_facts import CLOSED_AT_SOURCE
    from app.services.ctem_case_issue_fold import ended_unfixed
    from app.services.ctem_case_versions import flaw_of_case, patch_products
    from app.services.ctem_cases import as_utc
    from app.services.exposure_finding_holds import _stamp
    from app.services.exposure_finding_issues import views
    from app.services.exposure_findings import of_signals
    from app.services.exposure_replaced_records import current_findings

    by_pair: dict[tuple[str, str], list[CtemSignal]] = {}
    for signal in signals:
        if signal.source_provider and signal.source_external_id:
            key = (str(signal.source_provider).lower(), str(signal.source_external_id))
            by_pair.setdefault(key, []).append(signal)
    if not by_pair:
        return {}
    organization_id = signals[0].organization_id
    found = await db.execute(select(F).where(F.organization_id == organization_id, *of_signals(by_pair)))
    rows = views(found.scalars(), by_pair)
    products = patch_products(case) if case is not None else ()
    flaw = await flaw_of_case(db, case) if case is not None and rows else None
    out: dict[uuid.UUID, str] = {}
    for row, now in zip(rows, await current_findings(db, organization_id, rows, products, flaw), strict=True):
        for signal in by_pair.get((str(row.source_provider).lower(), str(row.external_id)), ()):
            mark = _stamp((signal.decision or {}).get(CLOSED_AT_SOURCE)) if now.row is row else None
            seen = as_utc(row.last_seen_at)
            is_open = now.open and not (mark is not None and seen is not None and mark >= seen)
            unfixed = row.state in UNFIXED_STATES or bool(ended_unfixed(signal))
            found_state = "open" if is_open else "ended" if unfixed else "fixed"
            out[signal.id] = min(out.get(signal.id, found_state), found_state, key=_WORST.index)
    return out


async def left_open(
    db: AsyncSession, case: CtemCase, *, now: datetime, checked: bool = False, inventory: bool = False
) -> str | None:
    """What *case* was accepted for that is not proven fixed, ``None`` when nothing is left.

    *checked*: a conclusive check proves the members no source reports on (a control, an exposure), but never one its
    source still lists. *inventory*: the inventory proves the source issues, open at source for a version nobody runs.
    """
    from app.services.ctem.signals.case_link import SIGNAL_SOURCE
    from app.services.ctem_accepted_risks import source_issue_of
    from app.services.ctem_scoped_join_repair import other_fix

    row = await newest_entry(db, case.id)
    if row is None:
        return "its accepted risk is not in the ledger yet"
    members = list((await db.execute(select(CtemCaseIssue).where(CtemCaseIssue.case_id == case.id))).scalars())
    if not inventory and any(m.open and m.source != SIGNAL_SOURCE for m in members):
        return "an issue of the case is open at source"
    signals = list((await db.execute(select(CtemSignal).where(CtemSignal.case_id == case.id))).scalars())
    waiting = {m.external_id for m in members if m.open and m.source == SIGNAL_SOURCE}
    # The signal of a source issue follows its issue, a member of its own.
    issues = {f"{m.source}:{m.external_id}" for m in members if m.source != SIGNAL_SOURCE}
    waiting -= {str(s.id) for s in signals if source_issue_of(s) in issues}
    if waiting and not checked:
        return "a finding of the case is open"
    # #6828: a check of this fix proves nothing about a finding of another one.
    if any(str(s.id) in waiting and other_fix(s, case) for s in signals):
        return "a finding of another fix is open on the case"
    if "open" in (await source_states(db, signals, case)).values():
        return "a finding of the case is open at its source"
    return await _held_open(db, case, row, now=now)


async def _held_open(db: AsyncSession, case: CtemCase, row: CtemAcceptedRisk, *, now: datetime) -> str | None:
    """A signal the entry *row* holds off every case that is not fixed at its source.

    A signal two entries only hold together counts for both; one that others hold without *row* does not.
    """
    from app.services import ctem_accepted_risks as ledger
    from app.services.ctem_accepted_risk_edit import _held_signals

    entry = ledger.entry_of(row)
    own = {str(row.id), str(case.id)}
    named: list[tuple[CtemSignal, bool]] = []
    async for signal in _held_signals(db, row.organization_id, true()):
        params = (signal.decision or {}).get("reason_params")
        recorded = isinstance(params, dict) and bool(own & {params.get("entry_id"), params.get("case_id")})
        if recorded or ledger.names_flaw_of(entry, signal):
            named.append((signal, recorded))
    if not named:
        return None
    states = await source_states(db, [signal for signal, _ in named], case)
    others = [
        e for e in await ledger.entries_in_force(db, row.organization_id, row.vertical, now=now) if e.id != row.id
    ]
    for signal, recorded in named:
        if states.get(signal.id) == "fixed":
            continue
        if not recorded:
            alone = await ledger.covering(db, signal, vertical=row.vertical, now=now, entries=(entry,))
            if not alone.held:
                without = await ledger.covering(db, signal, vertical=row.vertical, now=now, entries=others)
                if without.held and not without.unread:
                    continue
        return "a finding its accepted risk holds is not fixed at its source"
    return None


def is_proof(event: Any, signal: Any = None) -> bool:
    """Whether *event*, the newest close or reopen of a member, closed it on a proof of the fix (pure).

    *signal* is the member's own: a source close that wrote its own evidence instead of the usual reason (the version
    a manifest pins) is told by the mark it left on the signal at the same instant.
    """
    from app.services import ctem_case_loop as loop
    from app.services import ctem_cases as rules
    from app.services.ctem.assets.signal_facts import CLOSED_AT_SOURCE
    from app.services.ctem.core.system_actor import SYSTEM_ACTOR
    from app.services.ctem_case_asset_retire import ARCHIVED
    from app.services.ctem_case_issue_fold import ended_unfixed
    from app.services.ctem_source_reopen import is_source_close

    if event is None or event.kind != "issue_closed" or event.actor != SYSTEM_ACTOR:
        return False
    if signal is not None and ended_unfixed(signal):
        return False  # #6858: ignored or deleted at its source
    if event.evidence:
        return event.evidence in (rules.CLOSED_AT_SOURCE, rules.FIXED_BELOW_RUNNING)
    reason = str(event.reason or "")
    if reason.startswith(ARCHIVED):
        return False
    if reason.startswith((loop.COVERED_BY_INVENTORY, loop.VERSION_READ_BY_SOURCE)):
        return True
    mark = (getattr(signal, "decision", None) or {}).get(CLOSED_AT_SOURCE)
    return is_source_close(event.kind, event.actor, reason, at=event.at, mark=mark)


async def unproven_closes(db: AsyncSession, case: CtemCase) -> str | None:
    """Why the closed members of *case* prove nothing, ``None`` when each was closed on a proof."""
    from app.services import ctem_cases as rules
    from app.services.ctem.signals.case_link import SIGNAL_SOURCE

    members = list((await db.execute(select(CtemCaseIssue).where(CtemCaseIssue.case_id == case.id))).scalars())
    closed = [f"{m.source}:{m.external_id}" for m in members if not m.open]
    if not members:
        return "the case holds no finding"
    if not closed:
        return None
    event = CtemCaseEvent
    found = await db.execute(
        select(event)
        .where(event.case_id == case.id, event.kind.in_(("issue_closed", "issue_reopened")), event.issue.in_(closed))
        .distinct(event.issue)
        .order_by(event.issue, event.at.desc())
    )
    newest = {e.issue: e for e in found.scalars()}
    signals = {
        f"{SIGNAL_SOURCE}:{s.id}": s
        for s in (await db.execute(select(CtemSignal).where(CtemSignal.case_id == case.id))).scalars()
    }
    if not all(is_proof(newest.get(ref), signals.get(ref)) for ref in closed):
        return "a finding of the case was closed without a proof of its fix"
    row = await newest_entry(db, case.id)
    accepted_at = rules.as_utc(row.accepted_at) if row is not None else None
    closes = [at for ref in closed if (at := rules.as_utc(newest[ref].at)) is not None]
    if accepted_at is not None and closes and max(closes) < accepted_at:
        return "every finding was already closed when the risk was accepted"
    return None


async def not_proven(db: AsyncSession, case: CtemCase, *, now: datetime, inventory: bool = False) -> str | None:
    """Why a case whose members closed keeps its accepted risk, ``None`` when all it covers is proven fixed.

    *inventory*: every device was read on the fix (:func:`left_open`), so no running version is asked again.
    """
    from app.services.ctem_case_loop import source_close_hold

    why = await left_open(db, case, now=now, inventory=inventory) or await unproven_closes(db, case)
    return why or (None if inventory else await source_close_hold(db, case, strict=True))


# ── the close ───────────────────────────────────────────────────────────


async def end_entry(db: AsyncSession, case: CtemCase, *, actor: str, at: datetime, evidence: str) -> None:
    """End the entry of *case*, just resolved: fixed, with its *evidence*. One past its end date has expired."""
    from app.services import ctem_accepted_risks as ledger

    row = await ledger.entry_of_case(db, case.id)
    if row is None:
        return
    if ledger.status_of(row, at) == "expired":
        ledger.expire(db, row)
    else:
        ledger.end(db, row, actor=actor, at=at, reason=f"{FIXED}: {evidence}"[:1000])


async def resolve(
    db: AsyncSession, case: CtemCase, *, now: datetime, evidence: str, kind: str = FIXED, events: Any = None
) -> None:
    """Resolve *case* as the system, its accepted risk ended with it. The caller holds the row and has the proof."""
    from app.services import ctem_case_loop as loop
    from app.services.ctem.core.system_actor import SYSTEM_ACTOR
    from app.services.ctem_cases_store import cancel_on_close

    db.add(loop._transition(case, "resolved", now, evidence=evidence[:500]))
    case.resolution_kind = kind
    await end_entry(db, case, actor=SYSTEM_ACTOR, at=now, evidence=evidence)
    await cancel_on_close(db, case, state="resolved", actor=SYSTEM_ACTOR, actor_kind="system", now=now)
    if events is not None:
        events.add(loop.CASE_RESOLVED, loop.case_data(case), loop._event_id(loop.CASE_RESOLVED, case, now.isoformat()))
        events.verticals.add(case.vertical)
        events.frame(case, "state", now)


async def close_if_fixed(
    db: AsyncSession,
    case: CtemCase,
    *,
    now: datetime,
    note: str = SWEPT,
    provider: str = "",
    ref: str = "",
    events: Any = None,
) -> bool:
    """Resolve *case* when every member closed and all it was accepted for is proven fixed; whether it did.

    As an open case whose last member its source closed: a passing re-scan reference (*provider*, *ref*, else those of
    a member's signal), then ``resolved``. What holds it is logged, never written: the next sweep reads it again.
    """
    from app.services import ctem_case_loop as loop
    from app.services import ctem_cases as rules
    from app.services.ctem.core.check_results import RESCAN_KIND

    if why := await not_proven(db, case, now=now):
        logger.info("CTEM #6841: case %s keeps its state: %s", case.id, why)
        return False
    if not ref:
        about = select(CtemSignal.source_provider, CtemSignal.source_external_id).where(
            CtemSignal.case_id == case.id, CtemSignal.source_provider != "", CtemSignal.source_external_id != ""
        )
        known = (await db.execute(about.order_by(CtemSignal.last_seen_at.desc()).limit(1))).first()
        provider, ref = known or ("", "")
    if ref:
        await loop.record_validation(
            db,
            case,
            provider=provider,
            kind=RESCAN_KIND,
            ref=ref,
            result="passed",
            note=note[:300],
            events=events,
            now=now,
        )
    if case.state != "resolved":
        # No source reference to record, or the same one as before the flaw came back: the proof is the same.
        kind = FIXED if ref else rules.CLOSED_AT_SOURCE_KIND
        await resolve(db, case, now=now, evidence=note, kind=kind, events=events)
    return True


# ── the flaw comes back ─────────────────────────────────────────────────


def ended_as_fixed(row: CtemAcceptedRisk) -> bool:
    """Whether the system ended *row* on a proof: an entry a person or an agent ended never is (pure)."""
    from app.services.ctem.core.system_actor import SYSTEM_ACTOR

    last = (row.history or [{}])[-1]
    return (
        row.ended_at is not None
        and last.get("change") == "ended"
        and last.get("actor") == SYSTEM_ACTOR
        and str(last.get("reason") or "").startswith(f"{FIXED}: ")
    )


def _restorable(row: CtemAcceptedRisk | None, case: CtemCase, now: datetime) -> bool:
    """Whether *row* ended with the close *case* still stands on, before its own end date (pure)."""
    from app.services.ctem_cases import as_utc

    return (
        row is not None
        and case.state == "resolved"
        and ended_as_fixed(row)
        and as_utc(case.state_since) == as_utc(row.ended_at)
        and (row.expires_at is None or row.expires_at > now)
    )


def _put_back(db: AsyncSession, case: CtemCase, row: CtemAcceptedRisk, *, now: datetime, events: Any = None) -> None:
    from app.services import ctem_accepted_risks as ledger
    from app.services import ctem_case_loop as loop
    from app.services.ctem.core.system_actor import SYSTEM_ACTOR

    row.ended_at, row.recheck_at = None, row.expires_at
    ledger._log(row, "edited", actor=SYSTEM_ACTOR, at=now, reason=RESTORED)
    ledger._forget(db)
    db.add(loop._transition(case, ACCEPTED, now, reason=RESTORED))
    case.resolution_kind = None
    case.accepted_reason, case.accepted_until = row.reason, row.expires_at
    logger.info("CTEM #6841: case %s is accepted again under entry %s", case.id, row.id)
    if events is not None:
        events.verticals.add(case.vertical)
        events.frame(case, "state", now)


async def restore(db: AsyncSession, case: CtemCase, *, now: datetime, events: Any = None) -> bool:
    """Put a resolved *case* whose finding is open again back under its accepted risk; whether it was.

    Every open member must be what the entry covers, and no signal of the case may bring a new fact. Otherwise the
    caller reopens the case as any other. The members are already set open; the caller holds the row and commits.
    """
    from app.services import ctem_accepted_risks as ledger
    from app.services.ctem.signals.case_link import SIGNAL_SOURCE

    row = await newest_entry(db, case.id)
    if row is None or not _restorable(row, case, now):
        return False
    entry = ledger.entry_of(row)
    await db.flush()
    members = (await db.execute(select(CtemCaseIssue).where(CtemCaseIssue.case_id == case.id))).scalars()
    back = {(m.source, m.external_id) for m in members if m.open}
    signals = list((await db.execute(select(CtemSignal).where(CtemSignal.case_id == case.id))).scalars())
    if not all(ledger.weighs(entry, signal) for signal in signals):
        return False
    issues = {issue for item in entry.items for issue in item.issues}
    if any(source != SIGNAL_SOURCE and f"{source}:{ref}" not in issues for source, ref in back):
        return False
    for signal in signals:
        if (SIGNAL_SOURCE, str(signal.id)) not in back or ledger.source_issue_of(signal) in issues:
            continue
        reading = await ledger.covering(db, signal, vertical=row.vertical, now=now, entries=(entry,))
        if not reading.held or reading.unread:
            return False
    _put_back(db, case, row, now=now, events=events)
    return True


async def restore_for(db: AsyncSession, signal: CtemSignal, *, vertical: str, now: datetime) -> Reading | None:
    """Restore the entry that ended as fixed and covers *signal*, about to open or join a case; what holds it then.

    A signal of no case yet: a new sighting of the flaw, or one the entry held. ``None`` when no such entry covers it.
    When the devices could not be compared the answer says so and nothing is restored: the signal waits.
    """
    from app.services import ctem_accepted_risks as ledger
    from app.services import ctem_case_loop as loop

    risk = CtemAcceptedRisk
    found = await db.execute(
        select(risk)
        .join(CtemCase, CtemCase.id == risk.case_id)
        .where(
            risk.organization_id == signal.organization_id,
            risk.vertical == vertical,
            risk.ended_at.is_not(None),
            or_(risk.expires_at.is_(None), risk.expires_at > now),
            CtemCase.state == "resolved",
            CtemCase.state_since == risk.ended_at,
        )
        .order_by(risk.created_at, risk.id)
    )
    ended = [row for row in found.scalars() if ended_as_fixed(row)]
    if not ended or (await source_states(db, [signal])).get(signal.id) in _SETTLED:
        return None
    for row in ended:
        reading = await ledger.covering(db, signal, vertical=vertical, now=now, entries=(ledger.entry_of(row),))
        if not reading.held:
            continue
        if reading.unread:
            return reading
        case = await loop.locked_case(db, row.case_id) if row.case_id is not None else None
        if case is None or not _restorable(row, case, now):
            continue
        _put_back(db, case, row, now=now)
        await db.flush()
        return reading
    return None


async def still_fixed(db: AsyncSession, signal: CtemSignal) -> bool:
    """Whether *signal*, held by an entry that ended as fixed, is still fixed at its source: nothing to decide."""
    params = (signal.decision or {}).get("reason_params")
    try:
        entry_id = uuid.UUID(str(params.get("entry_id"))) if isinstance(params, dict) else None
    except ValueError:
        return False
    row = await db.get(CtemAcceptedRisk, entry_id) if entry_id is not None else None
    if row is None or not ended_as_fixed(row):
        return False
    return (await source_states(db, [signal])).get(signal.id) in _SETTLED


async def wake_returned(db: AsyncSession, *, now: datetime) -> int:
    """Have the signals an entry ended as fixed held read again once their source lists them again; how many entries.

    Such a signal stays aside while it is fixed (:func:`still_fixed`). The re-read is that of any ended entry
    (``ctem_settled_recheck.accepted_due``).
    """
    from app.services.ctem_accepted_risk_edit import _held_signals

    risk = CtemAcceptedRisk
    settled = {
        str(row.id): row
        for row in (
            await db.execute(
                select(risk).where(
                    risk.ended_at.is_not(None),
                    risk.recheck_at.is_(None),
                    cast(risk.history, String).contains(f'"{FIXED}: '),
                )
            )
        )
        .scalars()
        .all()
        if ended_as_fixed(row)
    }
    if not settled:
        return 0
    held_by = CtemSignal.decision["reason_params"]["entry_id"].astext
    woken = 0
    for organization_id in {row.organization_id for row in settled.values()}:
        signals = [s async for s in _held_signals(db, organization_id, held_by.in_(sorted(settled)))]
        states = await source_states(db, signals) if signals else {}
        for signal in signals:
            row = settled[signal.decision["reason_params"]["entry_id"]]
            if row.recheck_at is None and states.get(signal.id) not in _SETTLED:
                row.recheck_at = now
                woken += 1
    return woken


# ── the sweep ───────────────────────────────────────────────────────────


def _expired_event() -> Any:
    return and_(
        CtemCaseEvent.kind == "state",
        CtemCaseEvent.from_value == ACCEPTED,
        CtemCaseEvent.to_value == "new",
        CtemCaseEvent.reason == EXPIRED,
    )


async def _batch(db: AsyncSession, after: uuid.UUID | None) -> list[uuid.UUID]:
    """One batch of :func:`_nothing_open`."""
    return list((await db.execute(_nothing_open(after).limit(PASS_BATCH))).scalars().all())


def _nothing_open(after: uuid.UUID | None) -> Select[tuple[uuid.UUID]]:
    """The cases after *after*, in id order: accepted, or back to ``new`` at their end date, with members and none open."""
    member = select(CtemCaseIssue.id).where(CtemCaseIssue.case_id == CtemCase.id)
    expired = select(CtemCaseEvent.id).where(CtemCaseEvent.case_id == CtemCase.id, _expired_event())
    query = select(CtemCase.id).where(
        or_(CtemCase.state == ACCEPTED, and_(CtemCase.state == "new", expired.exists())),
        CtemCase.demo.is_(False),
        member.exists(),
        ~member.where(CtemCaseIssue.open.is_(True)).exists(),
    )
    if after is not None:
        query = query.where(CtemCase.id > after)
    return query.order_by(CtemCase.id)


async def _left_alone(db: AsyncSession, case: CtemCase) -> bool:
    """Whether *case*, in ``new``, is there by its expiry with nobody at work on it since."""
    from app.services.ctem.core.system_actor import SYSTEM_ACTOR

    event = CtemCaseEvent
    moves = select(event).where(event.case_id == case.id, event.kind == "state").order_by(event.at.desc()).limit(1)
    last = (await db.execute(moves)).scalars().first()
    if last is None or (last.from_value, last.to_value, last.reason) != (ACCEPTED, "new", EXPIRED):
        return False
    since = select(event.id).where(event.case_id == case.id, event.at >= last.at, event.actor != SYSTEM_ACTOR)
    return (await db.execute(since.limit(1))).first() is None


async def close_fixed_acceptances(
    db: AsyncSession,
    *,
    events: Any = None,
    now: datetime | None = None,
    deadline: float | None = None,
    run: PassRun | None = None,
) -> int:
    """Resolve the accepted cases with nothing left open; how many. The caller commits and publishes *events*.

    With *deadline* (a ``time.monotonic()`` value) the pass stops before the next case past it. *run* (#6914) says
    after which case to start and is told where the pass stopped.
    """
    from app.services import ctem_case_loop as loop
    from app.services.ctem.core.deadline import past_deadline
    from app.services.ctem_sweep_round import PassRun, cases_left

    now = now or datetime.now(UTC)
    run = run or PassRun()
    resolved = 0
    while ids := await _batch(db, run.after):
        for case_id in ids:
            if past_deadline(deadline):
                run.cut = True
                logger.info(
                    "CTEM #6841: the sweep reached its deadline; %d accepted case(s) left wait for the next one",
                    await cases_left(db, _nothing_open(run.after), CtemCase.id),
                )
                return resolved
            run.after = case_id
            try:
                async with db.begin_nested():
                    case = await loop.locked_case(db, case_id)
                    if case is None or case.state not in (ACCEPTED, "new"):
                        continue
                    if case.state == "new" and not await _left_alone(db, case):
                        continue
                    resolved += int(await close_if_fixed(db, case, now=now, events=events))
            except Exception:  # one case never stops the pass
                logger.warning("CTEM #6841: accepted case %s not read", case_id, exc_info=True)
        if len(ids) < PASS_BATCH:
            break
    await wake_returned(db, now=now)
    return resolved


__all__ = [
    "close_fixed_acceptances",
    "close_if_fixed",
    "end_entry",
    "ended_as_fixed",
    "is_proof",
    "left_open",
    "not_proven",
    "resolve",
    "restore",
    "restore_for",
    "still_fixed",
    "unproven_closes",
    "wake_returned",
]
