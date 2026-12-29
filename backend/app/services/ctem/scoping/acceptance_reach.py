# SPDX-License-Identifier: Apache-2.0

"""What a new or edited risk acceptance would cover."""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from datetime import datetime
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ctem_accepted_risk import CtemAcceptedRisk
from app.services.ctem.risks import accepted_risk_edit as ctem_accepted_risk_edit
from app.services.ctem.risks import accepted_risks as ledger
from app.services.ctem.scoping import acceptance_cover


def _may_cover(entries: Sequence[ledger.Entry], signal: Any) -> bool:
    """Whether one of *entries* is about something *signal* names, by its flaw, its subject or its fix (pure)."""
    from app.services.ctem.risks import case_keys
    from app.services.ctem.scoping import fix_resolution

    fix, device = fix_resolution.fix_of(signal), fix_resolution.device_fix_of(signal)
    keys = {fix.key, case_keys.canonical_key(fix.key), *(fix.aliases or ()), device.key if device else ""} - {""}
    return any(keys & entry.keys or ledger.names_flaw_of(entry, signal) for entry in entries)


async def _held_by(
    db: AsyncSession,
    rows: Sequence[CtemAcceptedRisk],
    *,
    others: Sequence[ledger.Entry],
    left: Sequence[ledger.Entry] | None,
    now: datetime,
) -> tuple[int, int, bool]:
    """How many signals *rows* hold, how many go back to the gate once *left* is all there is, and if that is a minimum.

    The signals counted on *rows* are read whole, never the latest of the organization: the page and the dialog give one
    figure. A signal counted on another entry is judged again too when it needs one of *rows* beside it. *others*: the
    entries in force that are not *rows*. *left* ``None``: nothing they cover changes.
    """
    from app.services.ctem.risks import accepted_risk_view as views

    organization_id, vertical = rows[0].organization_id, rows[0].vertical
    counts, keys = await views.signals_held(db, organization_id), views.holder_keys(rows)
    held, again, compared = sum(counts[key] for key in set(keys)), 0, 0
    if left is None:
        return held, again, False
    chosen = [ledger.entry_of(row) for row in rows]

    async def holds(signal: Any, entries: Sequence[ledger.Entry]) -> bool:
        return bool((await acceptance_cover.covering(db, signal, vertical=vertical, now=now, entries=entries)).held)

    async for signal in ctem_accepted_risk_edit._held_signals(db, organization_id, views.holder().in_(keys)):
        if _may_cover(left, signal):
            if compared == ctem_accepted_risk_edit.COMPARED_MAX:
                return held, again, True
            compared += 1
            if await holds(signal, left):
                continue
        again += 1
    async for signal in ctem_accepted_risk_edit._held_signals(db, organization_id, views.holder().not_in(keys)):
        if not (_may_cover(chosen, signal) and _may_cover(left, signal)):
            continue
        if compared == ctem_accepted_risk_edit.COMPARED_MAX:
            return held, again, True
        compared += 1
        if not await holds(signal, left) and await holds(signal, [*others, *chosen]):
            held, again = held + 1, again + 1
    return held, again, False


async def reach(
    db: AsyncSession, organization_id: uuid.UUID, vertical: str, entry: ledger.Entry, *, now: datetime
) -> tuple[list[Any], bool]:
    """The current open signals *entry* covers, on no case of its own; and whether more were not compared."""
    current, more = await ctem_accepted_risk_edit._open_signals(db, organization_id)
    found = []
    for signal in current:
        if not ledger.names_flaw_of(entry, signal) or (signal.case_id and signal.case_id == entry.case_id):
            continue
        if (await acceptance_cover.covering(db, signal, vertical=vertical, now=now, entries=[entry])).held:
            found.append(signal)
    return found, more


async def impact_of_new(
    db: AsyncSession, organization_id: uuid.UUID, vertical: str, items: Sequence[ledger.Item], *, now: datetime
) -> ctem_accepted_risk_edit.Impact:
    """What an entry added on *items* reaches among the current signals; writes nothing."""
    entry = ledger.Entry(
        id=uuid.uuid4(), origin="direct", case_id=None, title="", keys=frozenset(), items=tuple(items), facts=None,
        owner_user_id=None, owner_group_id=None, owner_name="", expires_at=None,
    )  # fmt: skip
    reached, more = await reach(db, organization_id, vertical, entry, now=now)
    cases = await ctem_accepted_risk_edit._open_cases_of(db, reached)
    return ctem_accepted_risk_edit.Impact(reaches=len(reached), reaches_cases=cases, reaches_more=more, widens=True)


async def impact_together(
    db: AsyncSession, rows: Sequence[CtemAcceptedRisk], change: ctem_accepted_risk_edit.Change, *, now: datetime
) -> tuple[ctem_accepted_risk_edit.Impact, int]:
    """What *change*, an end or a date, does to *rows* at once, and how many of their cases are still accepted.

    Writes nothing. Those cases reopen when the entries end: now, or on the date given. A signal two of them hold is
    judged again when both end, and counts once.
    """
    if not rows:
        return ctem_accepted_risk_edit.Impact(), 0
    ids = {row.id for row in rows}
    every = await ledger.entries_in_force(db, rows[0].organization_id, rows[0].vertical, now=now)
    others = [entry for entry in every if entry.id not in ids]
    held, again, more = await _held_by(db, rows, others=others, left=others if change.end else None, now=now)
    cases = sum([await ctem_accepted_risk_edit.live_case(db, row) is not None for row in rows])
    wider = any(ctem_accepted_risk_edit.widens(row, change) for row in rows)
    return ctem_accepted_risk_edit.Impact(held=held, judged_again=again, more=more, widens=wider), cases


async def impact(db: AsyncSession, row: CtemAcceptedRisk, change: ctem_accepted_risk_edit.Change, *, now: datetime) -> ctem_accepted_risk_edit.Impact:
    """What *change* will do to the signals and the case of *row*; writes nothing."""
    case = await ctem_accepted_risk_edit.live_case(db, row)
    others = [
        e for e in await ledger.entries_in_force(db, row.organization_id, row.vertical, now=now) if e.id != row.id
    ]
    after = ctem_accepted_risk_edit.changed_entry(row, change)
    left = others if change.end else [*others, after] if change.items is not None else None
    held, again, more = 0, 0, False
    if ledger.status_of(row, now) == "active":
        held, again, more = await _held_by(db, [row], others=others, left=left, now=now)
    wider = ctem_accepted_risk_edit.widens(row, change)
    reached: list[Any] = []
    reaches_more = False
    if wider and change.items is not None:
        reached, reaches_more = await reach(db, row.organization_id, row.vertical, after, now=now)
    return ctem_accepted_risk_edit.Impact(
        held=held,
        judged_again=again,
        reaches=len(reached),
        reaches_cases=await ctem_accepted_risk_edit._open_cases_of(db, reached),
        more=more,
        reaches_more=reaches_more,
        reopens=case.id if change.end and case is not None else None,
        widens=wider,
    )
