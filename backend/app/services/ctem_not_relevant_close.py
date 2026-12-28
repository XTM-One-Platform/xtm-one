# SPDX-License-Identifier: Apache-2.0

"""CTEM Cases: what holds an agent's ``not_relevant`` close, and which person's decision lifts it (#6415, #6646).

Two things hold it, whatever the autonomy level:

- the newest scoping verdict, ``proven affected`` or not settled below the bar
  (``ctem_cases.not_relevant_close_refusal``);
- a check that proved the exposure, until a later conclusive pass (``ctem_case_check_evidence.open_exposure``),
  scoped or not. A failed detection or behaviour test says a control missed: it holds nothing.

Only a person's decision that chose this close lifts it (``ctem_close_decision.not_relevant_answer``), and only when
it was given on the facts that hold the close: an answer older than the first statement of the current verdict (the
same words, score and bar; restating them later changes nothing) or than the first check that proved the exposure
was given on other facts.

Reads only: ``ctem_cases_store.update_case`` writes. A person's own close is never held. The case sweep's own
not-relevant close asks the same :func:`holds_of` and says what its inventory read answers
(``ctem_case_unaffected_close.unanswered``, #6661).
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ctem_case import CtemCaseEvent
from app.services import ctem_cases as rules
from app.services.ctem_case_check_evidence import open_exposure
from app.services.ctem_case_scoping_origin import current_scoping, event_time, own_events

_FLOOR = datetime.min.replace(tzinfo=UTC)
#: The ``fact`` of a hold the scoping makes, and of one a check makes.
SCOPING_FACT = "the scoping verdict"
CHECK_FACT = "the check that proved the exposure"


@dataclass(frozen=True)
class Hold:
    """One fact that holds the close: why, what it is in a few words, and since when it is known."""

    why: str
    fact: str
    since: datetime
    #: When the fact was last proven, when that is later than *since*: a check that failed again.
    proven_at: datetime | None = None


def _run_flag(records: list[dict[str, Any]], record: Mapping[str, Any]) -> bool | None:
    """The first ``below_bar_settled`` *records*, oldest first, give the scoring run *record* names (#7177)."""

    def run_of(entry: Mapping[str, Any]) -> str:
        scorer = entry.get("scorer")
        return str((scorer.get("run_id") if isinstance(scorer, Mapping) else None) or "").strip().lower()

    run = run_of(record)
    flags = (r.get("below_bar_settled") for r in records if run and run_of(r) == run)
    return next((flag for flag in flags if isinstance(flag, bool)), None)


def _settled_flag(records: list[dict[str, Any]], record: dict[str, Any] | None) -> bool | None:
    """The ``below_bar_settled`` of *record*, else of the newest of *records* with the same score and bar.

    One scoring run has one flag (#7177): the first one *records*, oldest first, give the run a record names holds
    over a later one. A record that names no run is taken as written.
    """
    if record is not None and (first := _run_flag(records, record)) is not None:
        return first
    if record is not None and isinstance(record.get("below_bar_settled"), bool):
        return bool(record["below_bar_settled"])
    for older in reversed(records):
        if not isinstance(older.get("below_bar_settled"), bool):
            continue
        if record is None or (older.get("score"), older.get("bar")) == (record.get("score"), record.get("bar")):
            first = _run_flag(records, older)
            return bool(older["below_bar_settled"]) if first is None else first
    return None


def _records(rows: Iterable[Any]) -> list[tuple[datetime, dict[str, Any]]]:
    """The readable relevance records of *rows* with their time, in the order given."""
    from app.services import ctem_case_loop as loop

    read = ((event_time(r), loop.relevance_of(r.evidence)) for r in rows if r.kind == loop.RELEVANCE_KIND)
    return [(at, record) for at, record in read if record]


def scoping_of(
    rows: list[Any], *, note: str | None = None, relevance: dict[str, Any] | None = None
) -> dict[str, Any] | None:
    """``{verdict, score, bar, below_bar_settled}`` of the case's newest scoping verdict, ``None`` without one (pure).

    The verdict *note* states in this same write (with its *relevance* record), else the case's current stored one
    (``ctem_case_scoping_origin.current_scoping``: never a folded case's over its own, #6450) and the ``relevance``
    event written at its instant. A record without the flag takes it from the newest earlier record with the same
    score and bar (the same scoring, restated); a verdict with no record takes the newest stored record's flag,
    except ``proven not affected`` (an exposure proof settles it). A scoring run keeps the first flag recorded for it.
    """
    from app.services import ctem_case_loop as loop

    verdict = loop.scoping_verdict(note)
    current = current_scoping(rows) if verdict is None else None
    if verdict is None and current is None:
        return None
    stored = _records(current[1] if current is not None else own_events(rows))
    record = relevance if current is None else None
    if current is not None:
        verdict = loop.scoping_verdict(current[0].reason)
        record = next((r for at, r in reversed(stored) if at == event_time(current[0])), None)
    unread = record is None and verdict == loop.SCOPING_NOT_AFFECTED
    figures = record or {}
    return {
        "verdict": verdict,
        "score": figures.get("score"),
        "bar": figures.get("bar"),
        "below_bar_settled": None if unread else _settled_flag([r for _, r in stored], record),
    }


def scoping_since(
    rows: list[Any], *, now: datetime, note: str | None = None, relevance: dict[str, Any] | None = None
) -> datetime:
    """When the current scoping verdict was first stated with its score and bar (pure).

    A later note with the same verdict and figures, or with no figures, restates it, the one of this write included.
    """
    from app.services import ctem_case_loop as loop

    current = current_scoping(rows)
    group = current[1] if current is not None else own_events(rows)
    records = dict(_records(group))
    said = [
        (event_time(row), verdict, records.get(event_time(row)))
        for row in group
        if row.kind == "note" and (verdict := loop.scoping_verdict(row.reason)) is not None
    ]
    if (written := loop.scoping_verdict(note)) is not None:
        said.append((now, written, relevance))
    since, held, known = _FLOOR, None, None
    for at, verdict, record in said:
        figures = (record.get("score"), record.get("bar")) if record else None
        if verdict != held or (figures and known and figures != known):
            since, known = at, None
        held, known = verdict, figures or known
    return since


def _reference(entry: Mapping[str, Any]) -> str:
    return f"{entry.get('provider')}:{entry.get('ref')}"


def _written_at(entry: Mapping[str, Any]) -> datetime:
    try:
        return rules.as_utc(datetime.fromisoformat(str(entry.get("at")))) or _FLOOR
    except ValueError:
        return _FLOOR


def exposure_since(found: list[Mapping[str, Any]], rows: Iterable[Any]) -> datetime:
    """When the first of the checks that prove the exposure was recorded (pure).

    The same outcome written again refreshes its entry and writes no second event: the event keeps the first time.
    """
    failures: dict[str, datetime] = {}
    for row in rows:
        if row.kind == "validation" and row.to_value == "failed":
            failures[str(row.evidence)] = max(event_time(row), failures.get(str(row.evidence), _FLOOR))
    return min(failures.get(_reference(entry)) or _written_at(entry) for entry in found)


def _day(at: datetime) -> str:
    return at.astimezone(UTC).strftime("%Y-%m-%d %H:%M UTC")


def holds_of(
    case: Any,
    rows: list[Any],
    *,
    now: datetime,
    note: str | None = None,
    relevance: dict[str, Any] | None = None,
) -> list[Hold]:
    """What holds an agent's not-relevant close of *case*, read from its events *rows*, oldest first (pure)."""
    found: list[Hold] = []
    refusal = rules.not_relevant_close_refusal(scoping_of(rows, note=note, relevance=relevance))
    if refusal:
        since = scoping_since(rows, now=now, note=note, relevance=relevance)
        found.append(Hold(refusal, SCOPING_FACT, since))
    proofs = open_exposure(getattr(case, "validations", None))
    if proofs:
        why = (
            f"a check proved the exposure ({_reference(proofs[-1])} failed) and no later conclusive pass cleared it: "
            "an agent does not close the case as not relevant"
        )
        proven_at = max(max(_written_at(entry), _written_at({"at": entry.get("observed_at")})) for entry in proofs)
        found.append(Hold(why, CHECK_FACT, exposure_since(proofs, rows), proven_at))
    return found


async def held(
    db: AsyncSession,
    case: Any,
    *,
    now: datetime,
    note: str | None = None,
    relevance: dict[str, Any] | None = None,
    decision_item_id: object = None,
) -> str | None:
    """Why an agent does not close *case* as not relevant in this write, ``None`` when it may.

    *note* and *relevance* are those of the same write; *decision_item_id* the person's decision the agent applies.
    The text names what holds the close, the answer read and why it does not lift it, and what to do instead.
    """
    from app.services import ctem_case_loop as loop
    from app.services import ctem_close_decision as close_decision

    kinds = ("note", loop.RELEVANCE_KIND, "gate", "validation")
    query = select(CtemCaseEvent).where(CtemCaseEvent.case_id == case.id, CtemCaseEvent.kind.in_(kinds))
    rows = sorted(await db.scalars(query), key=event_time)
    found = holds_of(case, rows, now=now, note=note, relevance=relevance)
    if not found:
        return None
    closes, answer = await close_decision.not_relevant_answer(db, case, history=rows, decision_item_id=decision_item_id)
    newest = max(found, key=lambda hold: hold.since)
    if closes and answer is not None and answer.at >= newest.since:
        return None
    if closes and answer is not None:
        unmet = (
            f"decision {answer.item_id} chose this close on {_day(answer.at)}, before {newest.fact} of "
            f"{_day(newest.since)}: it was given on other facts, ask again on the current ones"
        )
    else:
        unmet = close_decision.why_not_relevant(answer)
    return f"{'; '.join(hold.why for hold in found)}. Not lifted: {unmet}. {rules.NOT_RELEVANT_INSTEAD}"


__all__ = [
    "CHECK_FACT",
    "SCOPING_FACT",
    "Hold",
    "exposure_since",
    "held",
    "holds_of",
    "scoping_of",
    "scoping_since",
]
