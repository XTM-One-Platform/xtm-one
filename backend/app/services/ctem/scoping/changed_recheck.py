# SPDX-License-Identifier: Apache-2.0

"""The signals held for their scope, decided again once a person changes what holds them (#7355, #7389).

The scope gate reads the level of an asset from its criticality, its groups and its tags. A signal held because no
level was known, or one below the threshold, stays on the watchlist until something decides it again: a write by a
person marks the asset record (``signals_due_at``) and this pass takes the signals that name it. A change of the
criticality settings marks the exposure policy the same way, and the pass takes every signal held for its scope, once
no changed asset has any left to decide.

A change on many assets never opens a wave of cases: one run confirms at most ``CTEM_RECHECK_HELD_OPEN_CAP`` signals
(``scope_gate_store.held_open_cap``) then rests, and the case sweep opens under its own budget per minute. A signal
that joins an open case opens nothing and is not counted.

The events of a tracked organization held because no primary asset was linked to it are taken the same way, under the
same cap, once one is (#7464).
"""

from __future__ import annotations

import logging
import time
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import DateTime, bindparam, func, literal, or_, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ctem_signal import HELD_SCOPE_WHERE, MATCHED_ASSETS, CtemSignal
from app.models.domain_settings import ExposurePolicySettings as Policy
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
#: The reason of the rule #7389 replaced: no decision writes it any more, so a signal that holds it is always owed one.
REPLACED_REASON = "primary_asset_below_policy"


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


def _held(organization_id: uuid.UUID) -> tuple[Any, ...]:
    """The signals of the organization held for their scope."""
    return (CtemSignal.organization_id == organization_id, text(HELD_SCOPE_WHERE), store.not_rolled_back())


def _held_on(organization_id: uuid.UUID, names: Sequence[str]) -> tuple[Any, ...]:
    """Those held on one of the assets *names*, as ``ix_ctem_signals_held_assets`` holds them."""
    return (
        *_held(organization_id),
        text(f"{MATCHED_ASSETS} ?| CAST(:held_on AS text[])").bindparams(bindparam("held_on", list(names))),
    )


async def count_held_on(db: AsyncSession, organization_id: uuid.UUID, record_ids: Sequence[uuid.UUID]) -> int | None:
    """How many signals held on the assets of *record_ids* will be decided again (:func:`_count`)."""
    return await _count(db, organization_id, record_ids) if record_ids else 0


async def count_held(db: AsyncSession, organization_id: uuid.UUID) -> int | None:
    """How many signals a change of the criticality settings decides again (#7389, :func:`_count`)."""
    return await _count(db, organization_id, None)


async def _count(db: AsyncSession, organization_id: uuid.UUID, record_ids: Sequence[uuid.UUID] | None) -> int | None:
    """The signals held for their scope, on the assets of *record_ids* when given, ``COUNT_MAX + 1`` at most.

    ``None`` when they could not be counted in time: the write stands whatever the count answers.
    """
    try:
        async with db.begin_nested():
            limit = text("SELECT set_config('statement_timeout', :ms, true)")
            before = str((await db.execute(text("SELECT current_setting('statement_timeout')"))).scalar_one())
            await db.execute(limit, {"ms": str(COUNT_MS)})
            where = _held(organization_id)
            if record_ids is not None:
                where = _held_on(organization_id, await _names(db, organization_id, record_ids))
            held = select(CtemSignal.id).where(*where).limit(COUNT_MAX + 1).subquery()
            total = int((await db.execute(select(func.count()).select_from(held))).scalar_one())
            # The setting outlives a released savepoint: given back for the rest of the write.
            await db.execute(limit, {"ms": before})
            return total
    except Exception as exc:
        if store.session_unusable(exc):
            raise
        logger.info("CTEM #7355: the signals a change decides again were not counted", exc_info=True)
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


@dataclass(frozen=True)
class _Change:
    """One change whose signals are owed a new decision."""

    organization_id: uuid.UUID
    at: datetime
    #: The held signals it concerns, and those among them it still owes.
    held: tuple[Any, ...]
    owed: Any
    #: Clears the mark once nothing is owed; a mark set again meanwhile stays. ``None``: the change holds no mark.
    settle: Any


async def _linked_organizations(db: AsyncSession) -> list[_Change]:
    """#7464: the events of the tracked organizations linked to a primary asset since they were held for having none.

    No mark: a link is saved with the organization's profile, whose last save says when. Only the signals held for
    want of a link are taken, so an organization saved for another reason costs one more decision, once.
    """
    from app.services import organizations as orgs

    primary_id = await orgs.primary_organization_id(db)
    if primary_id is None:
        return []
    out: list[_Change] = []
    for organization, record in await orgs.tracked_profiles(db):
        if not orgs.linked_primary_assets(orgs.parse_tracked_profile(record.profile)):
            continue
        held = (
            CtemSignal.organization_id == primary_id,
            CtemSignal.subject_kind == "third_party",
            func.lower(CtemSignal.subject_ref) == organization.name.lower(),
            CtemSignal.state == "watchlist",
            CtemSignal.reason_code == "no_dependency",
            store.not_rolled_back(),
        )
        owed = store.decided_before(literal(record.updated_at, DateTime(timezone=True)))
        out.append(_Change(primary_id, record.updated_at, held, owed, None))
    return out


async def _changes(db: AsyncSession) -> list[_Change]:
    """The changes to work, in order: the changed records of one organization, one changed policy, the new links."""
    out: list[_Change] = []
    due = await _due_records(db)
    if due is not None:
        organization_id, record_ids, at = due
        out.append(
            _Change(
                organization_id,
                at,
                _held_on(organization_id, await _names(db, organization_id, record_ids)),
                store.decided_before(literal(at, DateTime(timezone=True))),
                update(Record)
                .where(Record.id.in_(record_ids), Record.signals_due_at <= at)
                .values(signals_due_at=None, updated_at=Record.updated_at),
            )
        )
    policy = (
        await db.execute(
            select(Policy.id, Policy.organization_id, Policy.signals_due_at)
            .where(Policy.signals_due_at.is_not(None))
            .order_by(Policy.signals_due_at)
            .limit(1)
        )
    ).first()
    if policy is not None and policy.signals_due_at is not None:
        policy_id, owner_id, changed_at = policy.id, policy.organization_id, policy.signals_due_at
        out.append(
            _Change(
                owner_id,
                changed_at,
                _held(owner_id),
                or_(
                    store.decided_before(literal(changed_at, DateTime(timezone=True))),
                    CtemSignal.reason_code == REPLACED_REASON,
                ),
                update(Policy)
                .where(Policy.id == policy_id, Policy.signals_due_at <= changed_at)
                .values(signals_due_at=None, updated_at=Policy.updated_at),
            )
        )
    return [*out, *await _linked_organizations(db)]


async def _select_owed(
    db: AsyncSession, change: _Change, *, at: datetime, progress: store.LookupRetryProgress
) -> list[CtemSignal]:
    """The next signals *change* owes a decision; ``[]`` when none can be taken now, its mark cleared once none is owed."""
    owed = [*change.held, change.owed]
    if change.settle is None and (await db.execute(select(CtemSignal.id).where(*owed).limit(1))).first() is None:
        return []
    read_at = store.profile_read_at(db, change.organization_id)
    if read_at is not None and read_at <= change.at:
        # The kept copy of the inventory and the policy predates the change: a decision on it would hold the signal
        # again.
        await gate_reads.refresh_gate_reads()
        return []
    tried = func.greatest(literal(change.at, DateTime(timezone=True)), at - timedelta(seconds=RETRY_SECONDS))
    started = time.monotonic()
    due = select(CtemSignal).where(*owed, gate_clock.recheck_clock() < tried).limit(READ_BATCH)
    rows = list((await db.execute(due)).scalars())
    progress.selected = len(rows)
    progress.phases["select"] = round(time.monotonic() - started, 3)
    if rows:
        return rows
    if (await db.execute(select(CtemSignal.id).where(*owed).limit(1))).first() is None:
        await db.execute(change.settle.execution_options(synchronize_session=False))
        await db.commit()
    else:
        _rest[0] = time.monotonic() + RETRY_SECONDS
    return []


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
    rows: list[CtemSignal] = []
    for change in await _changes(db):
        rows = await _select_owed(db, change, at=at, progress=progress)
        if rows:
            break
    if not rows:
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
    "count_held",
    "count_held_on",
    "recheck_changed",
]
