# SPDX-License-Identifier: Apache-2.0

"""The start-time check of a case run: is the case it names still there and open (#2289, #2320)?

A ``ctem_case.opened`` run can wait in the queue while its case is merged into
another, deleted, or closed. Started blind, the agent spent a whole model run on
a case that was gone or no longer open. At run start, before any model call:

- the case exists in one of ``OPEN_STATES``: the run goes ahead unchanged;
- the case exists in any other state (resolved, mitigated_watching,
  accepted_risk): the run is skipped at zero tokens, its summary naming the
  state (#2320);
- the case was merged away: the run goes ahead with ``merged_into`` (the
  survivor id, the merge time and actor) in its trigger context, so it reads
  the survivor first;
- the case is gone and was never merged: the run is skipped at zero tokens.

The check reads the trigger context alone (``event``, ``object_type``,
``object_id``), so a gate on another case event (a closed case for
``ctem_case.reopened``) can reuse :func:`case_start` with its own events.

:func:`events_start` is the earlier gate of every CTEM case event run, a batch
included (#2570, #3336): it reads EVERY event a run carries, drops only the
events of a case deleted and never merged, keeps a merged case's event with
``merged_into`` (the survivor) unless the survivor is already listed, and
answers what it dropped, so one merged or deleted case never ends a whole batch.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ctem_case import OPEN_STATES, CtemCase

#: The case events whose run is checked at start.
CHECKED_EVENTS: frozenset[str] = frozenset({"ctem_case.opened"})
#: The trigger context key a run of a merged-away case carries.
MERGED_INTO_KEY = "merged_into"
#: The error of a run skipped because its case is gone.
CASE_GONE = "case_gone"
#: The error of a run skipped because its case is no longer open (#2320).
CASE_NOT_OPEN = "case_not_open"
#: The error of a run skipped because its case is a demo copy (#3475).
CASE_DEMO = "case_demo"
#: The trigger context key listing the events :func:`events_start` dropped or followed (#3336).
DROPPED_KEY = "ctem_cases_dropped"
#: The case event whose run re-checks the stall at start (#4885).
STALL_CHECKED_EVENTS: frozenset[str] = frozenset({"ctem_case.stalled"})
#: The error of a stalled run skipped because the stall no longer holds (#4885).
STALL_GONE = "stall_gone"


@dataclass(frozen=True)
class CaseStart:
    """What a case run finds at start: ``proceed``, the context to add, the skip summary and error."""

    proceed: bool
    context: dict[str, Any]
    summary: str = ""
    error: str = CASE_GONE


def case_of(trigger_context: dict[str, Any] | None, events: frozenset[str] = CHECKED_EVENTS) -> uuid.UUID | None:
    """The case id a run's trigger context names for one of *events*, else ``None``."""
    context = trigger_context or {}
    if context.get("event") not in events or context.get("object_type") != "ctem_case":
        return None
    try:
        return uuid.UUID(str(context.get("object_id")))
    except (TypeError, ValueError):
        return None


def _the_case(title: str | None) -> str:
    """How a skip summary names the case: its title when known, never its id (#5708)."""
    title = (title or "").strip()
    return f'the case "{title}"' if title else "the case"


def _status_words(state: str) -> str:
    """A case status in words for a person: ``accepted_risk`` reads "accepted risk"."""
    return state.replace("_", " ")


async def case_start(db: AsyncSession, case_id: uuid.UUID) -> CaseStart:
    """The start verdict of a run about *case_id* (module docstring).

    A skip's ``summary`` is the sentence a person reads on the run (#5708): plain words, the case
    named by its title; ``error`` keeps the machine reason code for support.
    """
    from app.services.ctem.cases import cases_store as store

    found = (
        await db.execute(
            select(CtemCase.state, CtemCase.demo, CtemCase.demo_live, CtemCase.title).where(CtemCase.id == case_id)
        )
    ).one_or_none()
    state = found[0] if found is not None else None
    title = found[3] if found is not None else None
    # A copy gone live (#3528) is worked as in production.
    if found is not None and found[1] and not found[2]:
        # A demo case is outside the loop (#3475): a run that reached it anyway does nothing.
        return CaseStart(
            proceed=False,
            context={},
            summary=f"Skipped: {_the_case(title)} is a demo case, outside the loop. No model call.",
            error=CASE_DEMO,
        )
    if state is not None:
        if state in OPEN_STATES:
            return CaseStart(proceed=True, context={})
        return CaseStart(
            proceed=False,
            context={},
            summary=(
                f"Skipped: {_the_case(title)} was closed before the run started "
                f"(status: {_status_words(state)}). No model call."
            ),
            error=CASE_NOT_OPEN,
        )
    merged = await store.merged_into(db, case_id, organization_id=None)
    if merged is not None:
        return CaseStart(proceed=True, context={MERGED_INTO_KEY: _merged_context(merged)})
    return CaseStart(
        proceed=False,
        context={},
        summary="Skipped: the case was deleted before the run started. No model call.",
    )


async def stall_start(db: AsyncSession, case_id: uuid.UUID, *, run_id: uuid.UUID | None = None) -> CaseStart:
    """The start verdict of a ``ctem_case.stalled`` run (#4885): skipped when the stall no longer holds.

    The sweep raised the event while the case waited on nobody; by the time the run starts, a gate,
    a reminder, a re-test item, another loop run or a newer case event may answer it. Any other case
    (and a case gone: the other start checks decide) goes ahead.
    """
    from app.services.ctem.cases.case_stall import stale_stall

    why = await stale_stall(db, case_id, exclude_run=run_id)
    if why is None:
        return CaseStart(proceed=True, context={})
    return CaseStart(
        proceed=False,
        context={},
        summary=f"Skipped: the case no longer needs this run, {why}. No model call.",
        error=STALL_GONE,
    )


def _merged_context(merged: Any) -> dict[str, Any]:
    """The ``merged_into`` value a run of a merged-away case carries: the survivor, when, by whom."""
    return {
        "case_id": str(merged.survivor_id),
        "at": merged.at.isoformat(),
        "actor": merged.actor,
        "note": merged.answer(),
    }


@dataclass(frozen=True)
class EventsStart:
    """What :func:`events_start` keeps of a run's events, the lines naming what it changed, and whether it did."""

    events: list[dict[str, Any]]
    notes: list[str]
    changed: bool


def event_case(event: dict[str, Any]) -> uuid.UUID | None:
    """The CTEM case one event is about, else ``None`` (another object, no id, an id that is no UUID)."""
    if event.get("object_type") not in (None, "ctem_case"):
        return None
    raw = event.get("object_id") or event.get("case_id")
    if not raw:
        return None
    try:
        return uuid.UUID(str(raw))
    except (TypeError, ValueError):
        return None


async def _live_case_ids(db: AsyncSession, case_ids: set[uuid.UUID]) -> tuple[set[uuid.UUID], set[uuid.UUID]]:
    """Which of *case_ids* still exist, and which of those are demo cases (#3475), in one read."""
    rows = (
        await db.execute(select(CtemCase.id, CtemCase.demo, CtemCase.demo_live).where(CtemCase.id.in_(case_ids)))
    ).all()
    # A copy gone live (#3528) keeps its events, as in production.
    return {row[0] for row in rows}, {row[0] for row in rows if row[1] and not row[2]}


async def events_start(db: AsyncSession, events: list[dict[str, Any]]) -> EventsStart:
    """The events of a run left once the deleted cases are dropped and the merged ones followed (#3336).

    An event about no CTEM case, or about a case that exists, is kept as it is.
    An event of a case merged away is kept with ``merged_into`` (the survivor),
    unless the survivor is already listed by the batch: it is then dropped as
    worked by that event. An event of a case deleted and never merged is
    dropped. ``changed`` is ``False`` when every event was kept unchanged; an
    empty ``events`` means the run has nothing left to work.
    """
    from app.services.ctem.cases import cases_store as store

    case_ids = {case_id for event in events if (case_id := event_case(event)) is not None}
    if not case_ids:
        return EventsStart(events=list(events), notes=[], changed=False)
    live, demo = await _live_case_ids(db, case_ids)
    if live == case_ids and not demo:
        return EventsStart(events=list(events), notes=[], changed=False)
    listed = {str(case_id) for case_id in live}
    kept: list[dict[str, Any]] = []
    notes: list[str] = []
    for event in events:
        case_id = event_case(event)
        if case_id is not None and case_id in demo:
            notes.append(f"case {case_id} dropped: a demo case, outside the loop (#3475)")
            continue
        if case_id is None or case_id in live:
            kept.append(event)
            continue
        merged = await store.merged_into(db, case_id, organization_id=None)
        if merged is None:
            notes.append(f"case {case_id} dropped: deleted before the run started")
            continue
        survivor = str(merged.survivor_id)
        if survivor in listed:
            notes.append(f"case {case_id} dropped: merged into {survivor}, which this run already works")
            continue
        listed.add(survivor)
        kept.append({**event, MERGED_INTO_KEY: _merged_context(merged)})
        notes.append(f"case {case_id} merged into {survivor}: the run reads the survivor")
    return EventsStart(events=kept, notes=notes, changed=True)


__all__ = [
    "CASE_DEMO",
    "CASE_GONE",
    "CASE_NOT_OPEN",
    "CHECKED_EVENTS",
    "DROPPED_KEY",
    "MERGED_INTO_KEY",
    "STALL_CHECKED_EVENTS",
    "STALL_GONE",
    "CaseStart",
    "EventsStart",
    "case_of",
    "case_start",
    "event_case",
    "events_start",
    "stall_start",
]
