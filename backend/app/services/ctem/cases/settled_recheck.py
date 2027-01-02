# SPDX-License-Identifier: Apache-2.0

"""#6685, #6703, #6744: the signals held on a closed case or by an accepted risk, read again when that may have changed.

Two kinds: those held ``settled_not_relevant``, ``decided_no_new_fact`` or ``accepted_risk`` before the devices were
compared, once; and those an accepted risk holds, each time an entry ends, reaches its date or covers less
(:func:`accepted_due`).

No other pass takes these holds: only a new sighting decided them again, and a watchlist signal not seen for the
retention window is deleted. :func:`recheck_settled_holds` reads each one again with
:func:`app.services.ctem.scoping.settled_relevance.read_hold`, or for a person's decision with
:func:`app.services.ctem.scoping.acceptance_cover.covering` then :func:`app.services.ctem.scoping.decided_hold.read_decided`:

- held for a device no close or acceptance covered: it goes back through the scope gate, and the case sweep opens or
  joins its case. At most :data:`OPEN_MAX` signals a run, so a run leads to that many new cases at most; several
  devices of one key give one case. The per-minute opening budget still applies;
- still held: its reason is written again, true for each case that holds it, the decision names the rule, and the
  closed case gets no event. It is never selected again;
- the inventory cannot be read: nothing is decided, the signal waits behind the others.

#7583: a code finding held before its advisory was compared with those its closed case covered is read once too
(:func:`flaw_holds_select`). It goes back to the gate only for an advisory no close covered
(:func:`app.services.ctem.scoping.flaw_closes.never_covered`), within the same bounds.

#6728: the same run then reads, within the same bounds, the members of closed cases a sighting changed the devices of
before they were compared (:func:`app.services.ctem.cases.device_settle.settle`): the member gets its devices back, and a
device its case did not hold goes to the gate as a signal of its own.
"""

from __future__ import annotations

import logging
import time
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ctem_accepted_risk import CtemAcceptedRisk
from app.models.ctem_signal import (
    ACCEPTED_HOLD_WHERE,
    CASE_HOLD_WHERE,
    FLAW_HOLD_WHERE,
    HOLD_RULE_KEY,
    CtemSignal,
)
from app.services.ctem.cases import device_settle
from app.services.ctem.risks import accepted_device as accepted
from app.services.ctem.risks import accepted_risk_fixed
from app.services.ctem.risks.new_facts import HOLD_RULE, hold_rule
from app.services.ctem.scoping import acceptance_cover, admission, fix_resolution, flaw_closes, named_updates
from app.services.ctem.scoping import decided_hold as decided
from app.services.ctem.scoping import scope_gate_store as store
from app.services.ctem.scoping.settled_relevance import read_hold, write_hold
from app.services.ctem.signals import gate_clock
from app.services.ctem.signals import member_devices as members

logger = logging.getLogger(__name__)

#: The reasons of a signal an accepted risk holds.
_ACCEPTED_CODES = frozenset({"accepted_risk", "accepted_same_devices", "accepted_no_new_fact"})
#: The holds one run reads at most.
READ_BATCH = 200
#: The signals one run sends back to the gate at most.
OPEN_MAX = 10
#: How long the pass rests after a run that sent signals back or found less than a batch.
REST_SECONDS = 600.0
#: How long a hold that could not be read or decided waits before its next try.
RETRY_SECONDS = 120.0
#: The ``time.monotonic()`` value before which this process does not run the pass again.
_rest: list[float] = [0.0]


def settled_recheck_due() -> bool:
    """Whether the pass runs this cycle."""
    return time.monotonic() >= _rest[0]


def settled_holds_select(at: datetime, size: int) -> Any:
    """The selection: the holds on a case that name no rule, oldest attempt first."""
    return (
        select(CtemSignal)
        .where(text(CASE_HOLD_WHERE), gate_clock.recheck_clock() < at - timedelta(seconds=RETRY_SECONDS))
        .order_by(gate_clock.recheck_clock())
        .limit(size)
    )


def flaw_holds_select(at: datetime, size: int) -> Any:
    """The code findings held before their advisory was compared (#7583), oldest attempt first."""
    return (
        select(CtemSignal)
        .where(text(FLAW_HOLD_WHERE), gate_clock.recheck_clock() < at - timedelta(seconds=RETRY_SECONDS))
        .order_by(gate_clock.recheck_clock())
        .limit(size)
    )


async def _read_again(db: AsyncSession, row: CtemSignal, at: datetime) -> str:
    """Read the hold of *row* again, its reason written when it stands: ``held``, ``new device`` or ``unread``."""
    fix = fix_resolution.fix_of(row)
    keys = await named_updates.closed_keys(db, row, fix, "cyber")
    held = row.decision or {}
    if hold_rule(row) != HOLD_RULE and held.get("reason_code") not in _ACCEPTED_CODES:
        # #7583: sent back for an advisory its closed case never covered, and for nothing else.
        case_id = (held.get("reason_params") or {}).get("case_id")
        if await flaw_closes.never_covered(db, row, vertical="cyber", keys=keys, case_id=case_id):
            return "new device"
        if held.get(HOLD_RULE_KEY):
            return "held"
    if (row.decision or {}).get("reason_code") == admission.SETTLED_NOT_RELEVANT_CODE:
        settled = await read_hold(db, row, vertical="cyber", keys=keys)
        if settled.new_device or settled.unread:
            return "new device" if settled.new_device else "unread"
        if settled.held:
            write_hold(row, settled, at)
        return "held"
    acceptance = await acceptance_cover.covering(db, row, vertical="cyber", now=at)
    if acceptance.held and not acceptance.unread:
        await accepted.write_accepted(db, row, acceptance, at)
        return "held"
    decision = await decided.read_decided(db, row, vertical="cyber", keys=keys, now=at)
    if acceptance.unread or decision.unread:
        return "unread"
    if decision.held:
        decided.write_decided(row, decision, at)
        return "held"
    if (row.decision or {}).get("reason_code") in _ACCEPTED_CODES:
        if await accepted_risk_fixed.still_fixed(db, row):
            return "held"  # #6841: fixed at its source; it is read again when the source lists it again.
        return "new device"  # Nothing holds it any more: its accepted risk ended, or covers less.
    return "new device" if acceptance.new_device or decision.new_device else "held"


async def accepted_due(db: AsyncSession, at: datetime, size: int) -> list[CtemSignal]:
    """The signals held by an accepted risk, to read again since an entry ended or was narrowed (#6744).

    Oldest attempt first, those tried before the change. An entry none is left for is due next on its end date.
    """
    risk, clock = CtemAcceptedRisk, gate_clock.recheck_clock()
    query = select(risk).where(risk.recheck_at <= at).order_by(risk.recheck_at)
    out: list[CtemSignal] = []
    for entry in list((await db.execute(query)).scalars()):
        held = select(CtemSignal).where(
            CtemSignal.organization_id == entry.organization_id, text(ACCEPTED_HOLD_WHERE), clock < entry.recheck_at
        )
        if out:
            held = held.where(CtemSignal.id.not_in([row.id for row in out]))
        found = list((await db.execute(held.order_by(clock).limit(max(size - len(out), 0)))).scalars())
        out += found
        if not found and len(out) < size and not any(r.organization_id == entry.organization_id for r in out):
            ahead = entry.ended_at is None and entry.expires_at is not None and entry.expires_at > at
            entry.recheck_at = entry.expires_at if ahead else None
    return out


async def recheck_settled_holds(
    db: AsyncSession,
    *,
    now: datetime | None = None,
    deadline: float | None = None,
    progress: store.LookupRetryProgress | None = None,
) -> dict[str, int]:
    """One run of the pass; commits as it goes and keeps *progress* current."""
    at = now or datetime.now(UTC)
    progress = progress if progress is not None else store.LookupRetryProgress()
    started = time.monotonic()
    rows: list[tuple[CtemSignal, Any]] = [
        (row, None) for row in (await db.execute(settled_holds_select(at, READ_BATCH))).scalars()
    ]
    if len(rows) < READ_BATCH:
        seen = {row.id for row, _ in rows}
        flaws = (await db.execute(flaw_holds_select(at, READ_BATCH - len(rows)))).scalars()
        rows += [(row, None) for row in flaws if row.id not in seen]
    if len(rows) < READ_BATCH:
        seen = {row.id for row, _ in rows}
        due = await accepted_due(db, at, READ_BATCH - len(rows))
        rows += [(row, None) for row in due if row.id not in seen]
    if len(rows) < READ_BATCH:
        tried = at - timedelta(seconds=RETRY_SECONDS)
        waiting = await db.execute(members.waiting_members_select(tried, READ_BATCH - len(rows)))
        rows += [(row, (event, case)) for row, event, case in waiting.all()]
    progress.selected = len(rows)
    progress.phases["select"] = round(time.monotonic() - started, 3)
    counts: dict[str, int] = {}
    moved: list[CtemSignal] = []
    started = time.monotonic()
    for index, (row, member) in enumerate(rows):
        late = index and deadline is not None and time.monotonic() >= deadline - store.DECIDE_RESERVE_SECONDS
        if late or len(moved) >= OPEN_MAX:
            counts["deferred"] = counts.get("deferred", 0) + len(rows) - index
            break
        # Read now: a savepoint rolled back on a database error expires the row.
        row_id = row.id
        try:
            async with db.begin_nested():
                if member is None:
                    reading, sent = await _read_again(db, row, at), row
                else:
                    reading, own = await device_settle.settle(db, row, *member, at=at)
                    sent = own or row
        except Exception as exc:
            if store.session_unusable(exc):
                raise
            logger.warning("CTEM #6685: hold of signal %s not read; tried again later", row_id, exc_info=True)
            store.mark_gate_attempt(row, at)
            counts["failed"] = counts.get("failed", 0) + 1
            continue
        if reading == "new device":
            moved.append(sent)
        elif reading == "unread":
            store.mark_gate_attempt(row, at)
            counts["deferred"] = counts.get("deferred", 0) + 1
        else:
            if member is None:
                row.decision = {**(row.decision or {}), HOLD_RULE_KEY: hold_rule(row)}
                store.mark_gate_attempt(row, at)
            counts["still_held"] = counts.get("still_held", 0) + 1
    progress.phases["read"] = round(time.monotonic() - started, 3)
    await db.commit()
    progress.committed = dict(counts)
    if moved:
        done = await store._decide_again(
            db,
            moved,
            now=at,
            isolate=True,
            deadline=deadline,
            phases=progress.phases,
            rotate=True,
            row_seconds=store.LOOKUP_RETRY_ROW_SECONDS,
            owed=True,
        )
        for state, count in done.items():
            counts[state] = counts.get(state, 0) + count
        await db.commit()
        progress.committed = dict(counts)
    goes_on = len(rows) == READ_BATCH and not moved and not store.new_backlog_high()
    _rest[0] = 0.0 if goes_on else time.monotonic() + REST_SECONDS
    return counts


__all__ = [
    "OPEN_MAX",
    "READ_BATCH",
    "flaw_holds_select",
    "recheck_settled_holds",
    "settled_holds_select",
    "settled_recheck_due",
]
