# SPDX-License-Identifier: Apache-2.0

"""#6744: change an entry of the accepted-risk ledger, and what the change will do, read before it is made.

A :class:`Change` corrects the reason, the owner, the end date or what the entry covers, or ends it. :func:`impact`
says what it will do and writes nothing: whether a case reopens, how many of the signals held now go back to the scope
gate, how many current signals it reaches from now on. :func:`apply` makes the change; the held signals follow in the
recheck pass (``ctem_settled_recheck``), which asks the same question as :func:`impact`.

The entry of an accepted case and the case are one decision: a change to one is written on both, and ending the entry
reopens the case. The caller checks the rights and commits.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ctem_accepted_risk import CtemAcceptedRisk
from app.services import ctem_accepted_risks as ledger

if TYPE_CHECKING:
    from app.models.ctem_case import CtemCase
    from app.services.ctem_case_loop import PendingEvents

#: The signals one impact read compares at most; past it the count is a minimum (``more``).
COMPARED_MAX = 500


class RiskChangeError(ValueError):
    """A change the ledger refuses; the message is for the person or the agent."""


class StaleRiskError(RiskChangeError):
    """The entry changed since it was read."""


@dataclass(frozen=True)
class Change:
    """What to change; a field left out is kept. *end* ends the entry, and nothing else is then read."""

    reason: str | None = None
    #: ``(person, team, name)``: one of them.
    owner: tuple[uuid.UUID | None, uuid.UUID | None, str] | None = None
    expires_at: datetime | None = None
    no_end_date: bool = False
    items: tuple[ledger.Item, ...] | None = None
    end: bool = False

    @property
    def dated(self) -> bool:
        return self.expires_at is not None or self.no_end_date


@dataclass(frozen=True)
class Impact:
    """What a change does. *held*: signals the entry holds now; *judged_again*: those that go back to the gate."""

    held: int = 0
    judged_again: int = 0
    #: Current open signals the change covers from now on: they stay where they are.
    reaches: int = 0
    #: More signals than :data:`COMPARED_MAX`: the counts are minimums.
    more: bool = False
    #: The case that reopens as New.
    reopens: uuid.UUID | None = None
    #: Whether it accepts more than before: a person's decision.
    widens: bool = False


def within(item: ledger.Item, others: Sequence[ledger.Item]) -> bool:
    """Whether *others* already cover everything *item* does, each of its flaws and subjects there (pure)."""

    def there(other: ledger.Item) -> bool:
        if other.where == ledger.EVERYWHERE:
            return True
        names = {ledger.fold(name) for name in item.devices.names}
        return other.where == item.where and names <= {ledger.fold(name) for name in other.devices.names}

    near = [other for other in others if there(other)]
    return (
        item.cves <= frozenset(cve for other in near for cve in other.cves)
        and item.subjects <= frozenset(subject for other in near for subject in other.subjects)
        and item.issues <= frozenset(issue for other in others for issue in other.issues)
    )


def widens(row: CtemAcceptedRisk, change: Change) -> bool:
    """Whether *change* accepts more than *row* does: another flaw or place, or a later end (pure)."""
    if change.end:
        return False
    if change.no_end_date and row.expires_at is not None:
        return True
    if change.expires_at is not None and row.expires_at is not None and change.expires_at > row.expires_at:
        return True
    held = [ledger.item_of(raw) for raw in row.covers or []]
    return change.items is not None and not all(within(item, held) for item in change.items)


def changed_entry(row: CtemAcceptedRisk, change: Change) -> ledger.Entry:
    """*row* as *change* leaves it, whether or not it is ended (pure)."""
    entry = ledger.entry_of(row)
    if change.items is not None:
        entry = replace(entry, items=change.items)
    return replace(entry, expires_at=change.expires_at if change.dated else entry.expires_at)


async def _signals(db: AsyncSession, row: CtemAcceptedRisk, *, held: bool) -> tuple[list[Any], bool]:
    """The signals an accepted risk holds, or those still open, newest first; and whether there are more."""
    from app.models.ctem_signal import ACCEPTED_HOLD_WHERE, CtemSignal

    where = text(ACCEPTED_HOLD_WHERE) if held else CtemSignal.state.in_(("new", "confirmed", "case_opened"))
    query = select(CtemSignal).where(CtemSignal.organization_id == row.organization_id, where)
    found = list((await db.execute(query.order_by(CtemSignal.updated_at.desc()).limit(COMPARED_MAX + 1))).scalars())
    return found[:COMPARED_MAX], len(found) > COMPARED_MAX


async def impact(db: AsyncSession, row: CtemAcceptedRisk, change: Change, *, now: datetime) -> Impact:
    """What *change* will do to the signals and the case of *row*; writes nothing."""
    case = await live_case(db, row)
    others = [
        e for e in await ledger.entries_in_force(db, row.organization_id, row.vertical, now=now) if e.id != row.id
    ]
    entry, after = ledger.entry_of(row), changed_entry(row, change)
    left = others if change.end else [*others, after]
    active = ledger.status_of(row, now) == "active"

    async def holds(signal: Any, entries: Sequence[ledger.Entry]) -> bool:
        return bool((await ledger.covering(db, signal, vertical=row.vertical, now=now, entries=entries)).held)

    signals, more = await _signals(db, row, held=True) if active else ([], False)
    mine = [s for s in signals if ledger.names_flaw_of(entry, s) and await holds(s, [*others, entry])]
    # A signal another entry holds alone is not of this one.
    mine = [s for s in mine if not await holds(s, others)] if others else mine
    again = [s for s in mine if not await holds(s, left)] if change.end or change.items is not None else []
    wider = widens(row, change)
    reached: list[Any] = []
    if wider and change.items is not None:
        current, more_open = await _signals(db, row, held=False)
        reached = [
            s
            for s in current
            if ledger.names_flaw_of(after, s) and await holds(s, [after]) and s.case_id != row.case_id
        ]
        more = more or more_open
    return Impact(
        held=len(mine),
        judged_again=len(again),
        reaches=len(reached),
        more=more,
        reopens=case.id if change.end and case is not None else None,
        widens=wider,
    )


async def live_case(db: AsyncSession, row: CtemAcceptedRisk) -> CtemCase | None:
    """The case *row* was accepted on while it is still accepted."""
    from app.models.ctem_case import CtemCase

    case = await db.get(CtemCase, row.case_id) if row.case_id is not None else None
    return case if case is not None and case.state == "accepted_risk" else None


def check(row: CtemAcceptedRisk, change: Change, *, revision: str | None, now: datetime) -> None:
    """Refuse a change that cannot be made (:class:`RiskChangeError`); pure."""
    if revision is not None and revision != row.updated_at.isoformat():
        raise StaleRiskError("This accepted risk was changed since you opened it. Read it again: nothing was saved.")
    if ledger.status_of(row, now) != "active":
        raise RiskChangeError("This accepted risk has ended: it can be read, not changed.")
    if change.expires_at is not None and change.no_end_date:
        raise RiskChangeError("Give an end date or say that it has none, not both.")
    if change.expires_at is not None and change.expires_at <= now:
        raise RiskChangeError("The end date must be in the future. End the accepted risk to stop it now.")
    if change.reason is not None and not change.reason.strip():
        raise RiskChangeError("An accepted risk keeps a reason.")
    if change.items is not None and not any(item.cves or item.subjects for item in change.items):
        raise RiskChangeError("An accepted risk covers at least one flaw, product or finding. End it instead.")
    if change.items is not None and any(item.where != ledger.EVERYWHERE and not _placed(item) for item in change.items):
        raise RiskChangeError("Say where it applies: name the devices or groups, or everywhere.")


def _placed(item: ledger.Item) -> bool:
    return bool(item.devices.names) or item.where == ledger.NO_DEVICE


async def apply(
    db: AsyncSession,
    row: CtemAcceptedRisk,
    change: Change,
    *,
    actor: str,
    actor_kind: str,
    accepted: ledger.Acceptance,
    why: str,
    now: datetime,
    events: PendingEvents | None = None,
) -> None:
    """Make *change* on *row*, and on its case while it is accepted. *accepted* says whose words a new reason is."""
    from app.services import ctem_cases as rules
    from app.services import ctem_cases_store as store

    case = await live_case(db, row)
    if change.end:
        if case is not None:
            await store.update_case(
                db, case, actor=actor, actor_kind=actor_kind, state="new", reason=why, now=now, events=events
            )
        if row.ended_at is None:
            ledger.end(db, row, actor=actor, at=now, reason=why)
        return
    if change.items is not None:
        covers = [ledger.stored_item(item) for item in change.items]
        ledger.amend(db, row, actor=actor, at=now, why=why, covers=covers, to_confirm=[])
    owner = change.owner or (row.owner_user_id, row.owner_group_id, row.owner_name)
    reason = change.reason.strip()[:2000] if change.reason is not None else row.reason
    until = change.expires_at if change.dated else row.expires_at
    source = accepted.reason_source if change.reason is not None else row.reason_source
    if case is not None:
        case.accepted_until, case.accepted_reason = until, reason
        if change.owner is not None:
            rules.check_owner(case.state, owner[0] or owner[1])
            case.owner_user_id, case.owner_group_id = owner[0], owner[1]
        store.note_accepted_change(db, case, actor=actor, reason=why, now=now)
    ledger.amend(
        db,
        row,
        actor=actor,
        at=now,
        why=why,
        reason=reason,
        reason_source=source,
        expires_at=until,
        owner_user_id=owner[0],
        owner_group_id=owner[1],
        owner_name=owner[2],
    )
