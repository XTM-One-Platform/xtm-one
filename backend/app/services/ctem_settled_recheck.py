# SPDX-License-Identifier: Apache-2.0

"""#6685: the signals held ``settled_not_relevant`` before the devices were compared, read again once.

No other pass takes these holds: only a new sighting decided them again, and a watchlist signal not seen for the
retention window is deleted. :func:`recheck_settled_holds` reads each one again with
:func:`app.services.ctem_settled_relevance.read_hold`:

- held for a device no close covered: it goes back through the scope gate, and the case sweep opens or joins its
  case. At most :data:`OPEN_MAX` signals a run, so a run leads to that many new cases at most; several devices of one
  key give one case. The per-minute opening budget still applies;
- still held: its reason is written again, true for each case that holds it, the decision names the rule, and the
  closed case gets no event. It is never selected again;
- the inventory cannot be read: nothing is decided, the signal waits behind the others.
"""

from __future__ import annotations

import logging
import time
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ctem_signal import HOLD_RULE_KEY, SETTLED_HOLD_WHERE, CtemSignal
from app.services import ctem_scope_gate_store as store
from app.services.ctem_settled_relevance import HOLD_RULE, HoldReading, read_hold, write_hold

logger = logging.getLogger(__name__)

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
    """The selection: the settled holds that name no rule, oldest attempt first."""
    return (
        select(CtemSignal)
        .where(text(SETTLED_HOLD_WHERE), store.recheck_clock() < at - timedelta(seconds=RETRY_SECONDS))
        .order_by(store.recheck_clock())
        .limit(size)
    )


async def _read(db: AsyncSession, row: CtemSignal) -> HoldReading:
    from app.services import ctem_case_loop as loop

    fix = loop.fix_of(row)
    return await read_hold(db, row, vertical="cyber", keys=(fix.key, loop.canonical_key(fix.key), *fix.aliases))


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
    rows = list((await db.execute(settled_holds_select(at, READ_BATCH))).scalars())
    progress.selected = len(rows)
    progress.phases["select"] = round(time.monotonic() - started, 3)
    counts: dict[str, int] = {}
    moved: list[CtemSignal] = []
    started = time.monotonic()
    for index, row in enumerate(rows):
        late = index and deadline is not None and time.monotonic() >= deadline - store.DECIDE_RESERVE_SECONDS
        if late or len(moved) >= OPEN_MAX:
            counts["deferred"] = counts.get("deferred", 0) + len(rows) - index
            break
        # Read now: a savepoint rolled back on a database error expires the row.
        row_id = row.id
        try:
            async with db.begin_nested():
                reading = await _read(db, row)
        except Exception as exc:
            if store.session_unusable(exc):
                raise
            logger.warning("CTEM #6685: hold of signal %s not read; tried again later", row_id, exc_info=True)
            store.mark_gate_attempt(row, at)
            counts["failed"] = counts.get("failed", 0) + 1
            continue
        if reading.new_device:
            moved.append(row)
        elif reading.unread:
            store.mark_gate_attempt(row, at)
            counts["deferred"] = counts.get("deferred", 0) + 1
        else:
            if reading.held:
                write_hold(row, reading, at)
            row.decision = {**(row.decision or {}), HOLD_RULE_KEY: HOLD_RULE}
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
    "recheck_settled_holds",
    "settled_holds_select",
    "settled_recheck_due",
]
