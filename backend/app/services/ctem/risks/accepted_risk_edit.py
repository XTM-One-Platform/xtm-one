# SPDX-License-Identifier: Apache-2.0

"""#6744: change an entry of the accepted-risk ledger, and what the change will do, read before it is made.

A :class:`Change` corrects the reason, the owner, the end date or what the entry covers, or ends it. :func:`~app.services.ctem.scoping.acceptance_reach.impact`
says what it will do and writes nothing: whether a case reopens, how many of the signals held now go back to the scope
gate, how many current signals it reaches from now on. :func:`~app.services.ctem.cases.acceptance_edit.apply` makes the change; the held signals follow in the
recheck pass (``ctem_settled_recheck``), which asks the same question as :func:`~app.services.ctem.scoping.acceptance_reach.impact`.

The entry of an accepted case and the case are one decision: a change to one is written on both, and ending the entry
reopens the case. The caller checks the rights and commits.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ctem_accepted_risk import CtemAcceptedRisk
from app.services.ctem.assets.settled_devices import Devices
from app.services.ctem.core import access as ctem_access
from app.services.ctem.risks import accepted_risks as ledger

if TYPE_CHECKING:
    from app.models.ctem_case import CtemCase

#: The signals one impact read compares at most with what other entries cover, device by device; past it the count is a
#: minimum (``more``). A signal nothing else can cover is counted without a comparison, however many there are.
COMPARED_MAX = 500
#: The held signals read at once.
READ_PAGE = 500
ADMIN_ONLY = "Only an administrator changes an accepted risk that comes from no case or covers everywhere."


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
    #: Current open signals the change covers from now on: they stay where they are, but on the open case of an update
    #: that has other work left (#7356).
    reaches: int = 0
    #: The open cases those signals are on: they stay open.
    reaches_cases: int = 0
    #: Not every signal held was compared: *judged_again* is a minimum.
    more: bool = False
    #: Not every open signal was compared: *reaches* and *reaches_cases* are minimums.
    reaches_more: bool = False
    #: The case that reopens as New.
    reopens: uuid.UUID | None = None
    #: Whether it accepts more than before: a person's decision.
    widens: bool = False


async def refusal(
    db: AsyncSession, user: object, row: CtemAcceptedRisk | None, items: Sequence[ledger.Item] | None = None
) -> str | None:
    """Why *user* may not change *row*, to cover *items* when given; ``None`` when they may. One rule, API and tools.

    No *row* is an entry to write, of no case.
    """
    if await ctem_access.level(db, user) == "admin":
        return None
    if row is None or row.case_id is None:
        return ADMIN_ONLY
    covers = [*(ledger.item_of(raw) for raw in row.covers or []), *(items or ())]
    if any(item.where == ledger.EVERYWHERE for item in covers):
        return ADMIN_ONLY
    return await ctem_access.refusal(db, user, write=True)


async def audit(db: AsyncSession, user: Any, action: str, row: CtemAcceptedRisk, why: str, **details: str) -> None:
    """The audit line of a change to *row* (``create``, ``update``, ``end``)."""
    from app.services.audit import log_audit

    await log_audit(
        db,
        user=user,
        action=action,
        entity_type="ctem_accepted_risk",
        entity_id=row.id,
        entity_name=row.title[:255],
        summary=f"Accepted risk {row.title!r}: {action}"[:500],
        details={"why": why, "case_id": str(row.case_id) if row.case_id else None, **details},
    )


def without(items: Sequence[ledger.Item], what: Sequence[str], places: Sequence[str]) -> tuple[ledger.Item, ...]:
    """*items* less the flaws and subjects *what* on *places* (pure): only *what* is everywhere, only *places* is all.

    Raises :class:`RiskChangeError` when a name is not in the entry, or a place is taken out of ``everywhere``. A row
    left with some of its devices keeps their names alone: which address or id was of which device is not known, so
    none may still cover the device taken out.
    """
    flaws, there = {ledger.fold(w) for w in what}, {ledger.fold(p) for p in places}
    unknown = flaws | there
    kept: list[ledger.Item] = []
    for item in items:
        cves = frozenset(c for c in item.cves if not flaws or ledger.fold(c) in flaws)
        subjects = frozenset(s for s in item.subjects if not flaws or ledger.fold(s[1]) in flaws)
        names = tuple(n for n in item.devices.names if ledger.fold(n) in there)
        if not (cves or subjects) or (there and not names and item.where != ledger.EVERYWHERE):
            unknown -= {ledger.fold(c) for c in cves} | {ledger.fold(ref) for _, ref in subjects}
            kept.append(item)
            continue
        if there and item.where == ledger.EVERYWHERE:
            raise RiskChangeError("It covers everywhere: a place cannot be taken out. Remove the flaw or end it.")
        unknown -= {ledger.fold(c) for c in cves} | {ledger.fold(ref) for _, ref in subjects}
        unknown -= {ledger.fold(n) for n in names}
        # The scanner issues of a row name no flaw or device of their own: a narrowed row no longer holds by them.
        rest = replace(item, cves=item.cves - cves, subjects=item.subjects - subjects, issues=frozenset())
        if rest.cves or rest.subjects:
            kept.append(rest)
        left = tuple(n for n in item.devices.names if ledger.fold(n) not in there)
        if there and left and not item.devices.one:
            kept.append(replace(item, cves=cves, subjects=subjects, issues=frozenset(), devices=Devices(left)))
    if unknown:
        raise RiskChangeError(f"Not in this accepted risk: {', '.join(sorted(unknown))}. Nothing was changed.")
    return tuple(kept)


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


async def _open_signals(db: AsyncSession, organization_id: uuid.UUID) -> tuple[list[Any], bool]:
    """The signals still open, newest first, and whether there are more."""
    from app.models.ctem_signal import CtemSignal

    where = CtemSignal.state.in_(("new", "confirmed", "case_opened"))
    query = select(CtemSignal).where(CtemSignal.organization_id == organization_id, where)
    found = list((await db.execute(query.order_by(CtemSignal.updated_at.desc()).limit(COMPARED_MAX + 1))).scalars())
    return found[:COMPARED_MAX], len(found) > COMPARED_MAX


async def _held_signals(db: AsyncSession, organization_id: uuid.UUID, where: Any) -> AsyncIterator[Any]:
    """Every signal an accepted risk holds that matches *where*, read page by page."""
    from app.models.ctem_signal import ACCEPTED_HOLD_WHERE, CtemSignal

    base = select(CtemSignal).where(CtemSignal.organization_id == organization_id, text(ACCEPTED_HOLD_WHERE), where)
    query = base
    while True:
        found = list((await db.execute(query.order_by(CtemSignal.id).limit(READ_PAGE))).scalars())
        full, last = len(found) == READ_PAGE, found[-1].id if found else None
        for signal in found:
            yield signal
        if not full:
            return
        query = base.where(CtemSignal.id > last)


async def _open_cases_of(db: AsyncSession, signals: Sequence[Any]) -> int:
    from app.models.ctem_case import CtemCase

    ids = {signal.case_id for signal in signals if signal.case_id is not None}
    closed = ("resolved", "accepted_risk", "mitigated_watching")
    query = select(func.count()).select_from(CtemCase).where(CtemCase.id.in_(ids), CtemCase.state.not_in(closed))
    return int((await db.execute(query)).scalar_one()) if ids else 0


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
