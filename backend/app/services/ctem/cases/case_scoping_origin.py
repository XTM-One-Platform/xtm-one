# SPDX-License-Identifier: Apache-2.0

"""#6450: which scoping verdict of a case's history is its own, once merges moved other cases' events in.

``case_merge.merge_cases`` moves every event of a folded case to the survivor and keeps its time, so
the newest ``Verdict scoping:`` note of the survivor may be the folded case's. Each scoping event a merge
moves (the verdict note, its ``relevance`` record, its ``exposure_read`` record) is marked with the case it
came from, in ``from_value``, which these kinds leave empty otherwise:

- ``merged:<case id>``: an event of the folded case;
- ``merged-past:<case id>``: an event the folded case had itself taken from an earlier merge and that its own
  verdict already overruled: history only, never a verdict again.

:func:`current_scoping` is the one rule every reader uses:

1. the case's own newest verdict, whatever the folded cases said and when;
2. a case with none of its own takes the newest verdict of a case folded into it, each folded case speaking
   by its newest one, except ``proven not affected``: that settles the folded case's subject, never the
   survivor's, which then has no verdict until its loop scopes it.

Events merged before #6450 carry no mark and read as the case's own.
"""

from __future__ import annotations

import uuid
from collections.abc import Collection, Iterable
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

#: ``from_value`` of a scoping event a merge moved in from a folded case.
MERGED_PREFIX = "merged:"
#: ``from_value`` of one the folded case held from an earlier merge and did not read as its verdict.
MERGED_PAST_PREFIX = "merged-past:"


def merged_from(event: Any) -> str | None:
    """The id of the folded case a scoping *event* came from, ``None`` for the case's own; pure."""
    value = str(getattr(event, "from_value", None) or "")
    for prefix in (MERGED_PREFIX, MERGED_PAST_PREFIX):
        if value.startswith(prefix):
            return value.removeprefix(prefix)
    return None


def event_time(event: Any) -> datetime:
    """When *event* was written, in UTC; the earliest time when unknown."""
    from app.services.ctem.core import clock

    return clock.as_utc(getattr(event, "at", None)) or datetime.min.replace(tzinfo=UTC)


def _is_verdict(event: Any) -> bool:
    from app.services.ctem.cases.scoping_verdicts import scoping_verdict

    return getattr(event, "kind", None) == "note" and scoping_verdict(getattr(event, "reason", None)) is not None


def own_events(events: Iterable[Any]) -> list[Any]:
    """The *events* no merge brought in, oldest first; pure."""
    return sorted((e for e in events if merged_from(e) is None), key=event_time)


def current_scoping(events: Iterable[Any]) -> tuple[Any, list[Any]] | None:
    """``(note, events)``: the verdict note that holds for the case and the events of the case that wrote it.

    The events are oldest first, so the ``relevance`` and ``exposure_read`` records of the verdict are read
    from them alone. ``None`` when the case has no verdict (see the module's rule). Pure.
    """
    from app.services.ctem.cases.scoping_verdicts import SCOPING_NOT_AFFECTED, scoping_verdict

    rows = list(events)
    own = own_events(rows)
    notes = [e for e in own if _is_verdict(e)]
    if notes:
        return notes[-1], own
    folded: dict[str, list[Any]] = {}
    for row in rows:
        value = str(getattr(row, "from_value", None) or "")
        if value.startswith(MERGED_PREFIX):
            folded.setdefault(value, []).append(row)
    best: tuple[Any, list[Any]] | None = None
    for group in folded.values():
        group.sort(key=event_time)
        newest = next((e for e in reversed(group) if _is_verdict(e)), None)
        if newest is None or scoping_verdict(newest.reason) == SCOPING_NOT_AFFECTED:
            continue
        if best is None or event_time(newest) > event_time(best[0]):
            best = (newest, group)
    return best


async def _scoping_events(db: AsyncSession, case_ids: Collection[uuid.UUID]) -> dict[uuid.UUID, list[Any]]:
    """The verdict notes and their records of each of *case_ids*."""
    from app.models.ctem_case import CtemCaseEvent
    from app.services.ctem.cases.scoping_verdicts import EXPOSURE_READ_KIND
    from app.services.ctem.scoping.case_relevance import RELEVANCE_KIND

    found: dict[uuid.UUID, list[Any]] = {case_id: [] for case_id in case_ids}
    if not found:
        return found
    kinds = ("note", RELEVANCE_KIND, EXPOSURE_READ_KIND)
    query = select(CtemCaseEvent).where(CtemCaseEvent.case_id.in_(list(found)), CtemCaseEvent.kind.in_(kinds))
    for row in (await db.execute(query)).scalars().all():
        kind = getattr(row, "kind", None)
        case_id = getattr(row, "case_id", None)
        if case_id in found and kind in kinds and (kind != "note" or _is_verdict(row)):
            found[case_id].append(row)
    return found


async def not_affected_cases(db: AsyncSession, case_ids: Collection[uuid.UUID]) -> set[uuid.UUID]:
    """Those of *case_ids* whose scoping verdict is ``proven not affected``: a merge takes no urgency from them."""
    from app.services.ctem.cases.scoping_verdicts import SCOPING_NOT_AFFECTED, scoping_verdict

    settled: set[uuid.UUID] = set()
    for case_id, events in (await _scoping_events(db, case_ids)).items():
        current = current_scoping(events)
        if current is not None and scoping_verdict(current[0].reason) == SCOPING_NOT_AFFECTED:
            settled.add(case_id)
    return settled


async def mark_merged_scoping(db: AsyncSession, case_ids: Collection[uuid.UUID]) -> None:
    """Mark the scoping events of the cases about to be folded with the case they come from.

    Called before their events move to the survivor. The caller commits.
    """
    for case_id, events in (await _scoping_events(db, case_ids)).items():
        overruled = any(_is_verdict(e) and merged_from(e) is None for e in events)
        for event in events:
            value = event.from_value
            if value is None:
                event.from_value = f"{MERGED_PREFIX}{case_id}"
            elif overruled and value.startswith(MERGED_PREFIX):
                event.from_value = f"{MERGED_PAST_PREFIX}{value.removeprefix(MERGED_PREFIX)}"
    await db.flush()
