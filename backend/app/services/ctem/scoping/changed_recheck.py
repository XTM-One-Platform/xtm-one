# SPDX-License-Identifier: Apache-2.0

"""The signals held on an asset, decided again once a person changes its level (#7355).

The scope gate reads the level of an asset from its criticality, its groups and its tags. A signal held because no
level was known, or one below the threshold, stays on the watchlist until something decides it again: a write by a
person marks the asset record (``signals_due_at``) and this pass takes the signals that name it.

A change on many assets never opens a wave of cases: one run confirms at most ``CTEM_RECHECK_HELD_OPEN_CAP`` signals
(``scope_gate_store.held_open_cap``) then rests, and the case sweep opens under its own budget per minute. A signal
that joins an open case opens nothing and is not counted.
"""

from __future__ import annotations

import logging
import time
import uuid
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import DateTime, bindparam, func, literal, or_, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ctem_signal import HELD_SCOPE_WHERE, MATCHED_ASSETS, CtemSignal
from app.models.organization_asset_record import OrganizationAssetRecord as Record
from app.services.ctem.scoping import gate_reads
from app.services.ctem.scoping import scope_gate_store as store
from app.services.ctem.signals import gate_clock

logger = logging.getLogger(__name__)

#: The changed records one run takes at most, the oldest change first.
RECORD_BATCH = 50
#: The signals one run decides at most.
READ_BATCH = 200
#: How long the pass rests after a run that reached the confirmations it may make, or decided nothing.
REST_SECONDS = 600.0
#: How long a signal that could not be decided waits before its next try.
RETRY_SECONDS = 120.0
#: What the count of a write stops at: past it the page says "more than".
COUNT_MAX = 10_000
#: How long the count of a write may take; without an answer the page says the check without a figure.
COUNT_MS = 3_000
#: The ``time.monotonic()`` value before which this process does not run the pass again.
_rest: list[float] = [0.0]


def changed_recheck_due() -> bool:
    """Whether the pass runs this cycle."""
    return time.monotonic() >= _rest[0]


async def _names(db: AsyncSession, organization_id: uuid.UUID, record_ids: Sequence[uuid.UUID]) -> list[str]:
    """The names a signal may give the assets of *record_ids*: those of every record of each asset."""
    assets = select(Record.asset_id).where(
        Record.organization_id == organization_id, Record.id.in_(record_ids), Record.asset_id.is_not(None)
    )
    rows = await db.execute(
        select(Record.name)
        .where(Record.organization_id == organization_id, or_(Record.id.in_(record_ids), Record.asset_id.in_(assets)))
        .distinct()
    )
    return sorted({str(name) for name in rows.scalars() if name})


def _held_on(organization_id: uuid.UUID, names: Sequence[str]) -> tuple[Any, ...]:
    """The signals held for their scope on one of the assets *names*, as ``ix_ctem_signals_held_assets`` holds them."""
    return (
        CtemSignal.organization_id == organization_id,
        text(HELD_SCOPE_WHERE),
        text(f"{MATCHED_ASSETS} ?| CAST(:held_on AS text[])").bindparams(bindparam("held_on", list(names))),
        store.not_rolled_back(),
    )


async def count_held_on(db: AsyncSession, organization_id: uuid.UUID, record_ids: Sequence[uuid.UUID]) -> int | None:
    """How many signals held on the assets of *record_ids* will be decided again, ``COUNT_MAX + 1`` at most.

    ``None`` when they could not be counted in time: the write stands whatever the count answers.
    """
    if not record_ids:
        return 0
    try:
        async with db.begin_nested():
            limit = text("SELECT set_config('statement_timeout', :ms, true)")
            before = str((await db.execute(text("SELECT current_setting('statement_timeout')"))).scalar_one())
            await db.execute(limit, {"ms": str(COUNT_MS)})
            names = await _names(db, organization_id, record_ids)
            held = select(CtemSignal.id).where(*_held_on(organization_id, names)).limit(COUNT_MAX + 1).subquery()
            total = int((await db.execute(select(func.count()).select_from(held))).scalar_one())
            # The setting outlives a released savepoint: given back for the rest of the write.
            await db.execute(limit, {"ms": before})
            return total
    except Exception as exc:
        if store.session_unusable(exc):
            raise
        logger.info("CTEM #7355: the signals held on the changed assets were not counted", exc_info=True)
        return None


async def _due_records(db: AsyncSession) -> tuple[uuid.UUID, list[uuid.UUID], datetime] | None:
    """The next changed records of one organization, and when the newest of them changed."""
    rows = (
        await db.execute(
            select(Record.organization_id, Record.id, Record.signals_due_at)
            .where(Record.signals_due_at.is_not(None))
            .order_by(Record.signals_due_at)
            .limit(RECORD_BATCH)
        )
    ).all()
    if not rows:
        return None
    organization_id = rows[0][0]
    mine = [(record_id, at) for org, record_id, at in rows if org == organization_id and at is not None]
    return organization_id, [record_id for record_id, _at in mine], max(at for _id, at in mine)


async def recheck_changed(
    db: AsyncSession,
    *,
    now: datetime | None = None,
    deadline: float | None = None,
    progress: store.LookupRetryProgress | None = None,
) -> dict[str, int]:
    """One run of the pass; commits as it goes and keeps *progress* current."""
    at = now or datetime.now(UTC)
    progress = progress if progress is not None else store.LookupRetryProgress()
    due = await _due_records(db)
    if due is None:
        return {}
    organization_id, record_ids, changed_at = due
    read_at = store.profile_read_at(db, organization_id)
    if read_at is not None and read_at <= changed_at:
        # The kept copy of the inventory predates the change: a decision on it would hold the signal again.
        await gate_reads.refresh_gate_reads()
        return {}
    since = store.decided_before(literal(changed_at, DateTime(timezone=True)))
    owed = [*_held_on(organization_id, await _names(db, organization_id, record_ids)), since]
    clock = gate_clock.recheck_clock()
    tried = func.greatest(literal(changed_at, DateTime(timezone=True)), at - timedelta(seconds=RETRY_SECONDS))
    started = time.monotonic()
    rows = list((await db.execute(select(CtemSignal).where(*owed, clock < tried).limit(READ_BATCH))).scalars())
    progress.selected = len(rows)
    progress.phases["select"] = round(time.monotonic() - started, 3)
    if not rows:
        if (await db.execute(select(CtemSignal.id).where(*owed).limit(1))).first() is None:
            # Every signal held on them was decided since the change; one changed again meanwhile stays due.
            await db.execute(
                update(Record)
                .where(Record.id.in_(record_ids), Record.signals_due_at <= changed_at)
                .values(signals_due_at=None, updated_at=Record.updated_at)
                .execution_options(synchronize_session=False)
            )
            await db.commit()
        else:
            _rest[0] = time.monotonic() + RETRY_SECONDS
        return {}
    cap = store.held_open_cap()
    left = cap if cap > 0 else len(rows)
    counts: dict[str, int] = {}
    index = 0
    while index < len(rows) and left > 0:
        if index and deadline is not None and time.monotonic() >= deadline - store.DECIDE_RESERVE_SECONDS:
            break
        chunk = rows[index : index + min(left, store.LOOKUP_RETRY_CHUNK)]
        index += len(chunk)
        done = await store._decide_again(
            db,
            chunk,
            now=at,
            isolate=True,
            deadline=deadline,
            phases=progress.phases,
            rotate=True,
            row_seconds=store.LOOKUP_RETRY_ROW_SECONDS,
            owed=True,
        )
        await db.commit()
        for state, count in done.items():
            counts[state] = counts.get(state, 0) + count
        progress.committed = {state: count for state, count in counts.items() if state != "deferred"}
        if cap > 0:
            left -= int(done.get("confirmed") or 0)
        if done.get("deferred"):
            break
    if index < len(rows):
        counts["deferred"] = counts.get("deferred", 0) + len(rows) - index
    idle = not store._decided(counts)
    if left <= 0 or idle or store.new_backlog_high():
        _rest[0] = time.monotonic() + REST_SECONDS
    return counts


__all__ = [
    "COUNT_MAX",
    "READ_BATCH",
    "RECORD_BATCH",
    "changed_recheck_due",
    "count_held_on",
    "recheck_changed",
]
