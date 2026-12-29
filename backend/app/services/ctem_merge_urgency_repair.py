# SPDX-License-Identifier: Apache-2.0

"""#6450: once at upgrade, the priority and SLA an open case took from a case proven not affected are put back.

Before #6450 a merge gave the survivor the most urgent severity and SLA of every folded case, one scoped
``proven not affected`` included, and nothing could lower them again. The merge's own note
(``case_merge.MERGE_PRIORITY_REASON``) holds what the survivor had before.

A case is put back only when all of this holds, else it is left as it is:

- it is open, no demo, and its newest note that gave it a priority is the merge's, naming the values it held
  before (a ``none`` is not a value to go back to);
- its severity and its SLA are still the ones that note gave, and no later merge or split happened: a value
  changed since is never touched;
- every case folded by that merge was scoped ``proven not affected`` when it was folded. The moved notes do
  not say which case they were written on, so this is read from the stored tool call that wrote each note
  (:func:`written_on`): the run's ``update_ctem_case`` call, in progress at the note's instant, stating the
  same verdict, on one case. A note no stored call explains proves nothing, and the case is left;
- no signal that joined since is more urgent than the values put back.

The folded cases' verdict notes are then marked with their case (``ctem_case_scoping_origin``), and one
``note`` event records what was put back. Idempotent: that note is the newest, so a second pass changes
nothing. :func:`run_upgrade_repair` runs it once per :data:`UPGRADE_REPAIR_VERSION`.
"""

from __future__ import annotations

import logging
import re
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.utils import coerce_tool_arguments_object, format_exception_message

logger = logging.getLogger(__name__)

#: The repair the boot pass last ran; a new rule bumps it so the next boot runs again.
UPGRADE_REPAIR_VERSION = "6450"
#: The Redis key that records the boot repair ran for :data:`UPGRADE_REPAIR_VERSION`.
UPGRADE_MARKER_KEY = f"ctem:merge-urgency-repair:{UPGRADE_REPAIR_VERSION}"
_UPGRADE_LOCK_KEY = "ctem-merge-urgency-repair"
#: The start of every note that gives a case a priority (a merge, the #5690 fill, this repair).
_PRIORITY_NOTE = "Priority "
REPAIR_REASON = "put back: it came from a merged case proven not affected (#6450)"
#: How long before a note the tool call that wrote it may have started.
_CALL_WINDOW = timedelta(minutes=15)
#: The tool calls that write a case note.
_NOTE_CALLS: tuple[str, ...] = ("tool:update_ctem_case", "tool:bulk_update_ctem_cases")

_SEVERITY_MOVE = re.compile(r"priority (none|P\d) -> (P\d)")
_SLA_MOVE = re.compile(r"SLA (none|[^\s;]+) -> ([^\s;]+)")
_DUE_MOVE = re.compile(r"due date none -> ([^\s;]+)")


def _time(value: str) -> datetime | None:
    from app.services.ctem.core import clock

    try:
        return clock.as_utc(datetime.fromisoformat(value))
    except ValueError:
        return None


def taken_values(reason: str | None) -> dict[str, tuple[Any, Any]] | None:
    """What a merge's priority note says it changed, ``{field: (before, given)}``; pure.

    ``severity`` and ``sla`` when the note names them, ``due`` (before is ``None``: the merge only fills an
    empty one). ``None`` when the note holds no previous priority or SLA to go back to.
    """
    line = reason or ""
    out: dict[str, tuple[Any, Any]] = {}
    severity, sla, due = _SEVERITY_MOVE.search(line), _SLA_MOVE.search(line), _DUE_MOVE.search(line)
    if severity:
        out["severity"] = (severity.group(1), severity.group(2))
    if sla:
        before, given = _time(sla.group(1)), _time(sla.group(2))
        if before is None or given is None:
            return None
        out["sla"] = (before, given)
    if due:
        out["due"] = (None, _time(due.group(1)))
    if not (severity or sla) or (severity and severity.group(1) == "none"):
        return None
    return out


async def written_on(db: AsyncSession, note: Any) -> str | None:
    """The case id the stored tool call that wrote *note* names, ``None`` when no single one does.

    The id as the call gave it: a whole id or its first characters.
    """
    from app.models.llm_trace import LLMSpan
    from app.services.ctem.cases.scoping_verdicts import scoping_verdict
    from app.services.ctem.core import clock

    at = clock.as_utc(note.at)
    if at is None:
        return None
    calls = await db.scalars(
        select(LLMSpan.tool_arguments).where(
            LLMSpan.type == "TOOL",
            LLMSpan.name.in_(_NOTE_CALLS),
            LLMSpan.started_at >= at - _CALL_WINDOW,
            LLMSpan.started_at <= at,
            LLMSpan.ended_at >= at,
        )
    )
    named: set[str] = set()
    for call in calls:
        arguments = coerce_tool_arguments_object(call) or {}
        if scoping_verdict(str(arguments.get("note") or "")) != scoping_verdict(note.reason):
            continue
        ids = [arguments.get("case_id"), *(arguments.get("case_ids") or [])]
        named.update(str(i).strip().lower() for i in ids if i)
    return named.pop() if len(named) == 1 else None


async def not_affected_notes(db: AsyncSession, notes: list[Any], folded_id: str) -> list[Any]:
    """The verdict notes of the folded case *folded_id* when its newest is ``proven not affected``, else ``[]``.

    *notes* are the survivor's verdict notes up to the merge, newest first. The walk stops at the first note
    no stored call explains: before the folded case's newest is found, that proves nothing.
    """
    from app.services.ctem.cases.scoping_verdicts import SCOPING_NOT_AFFECTED, scoping_verdict

    found: list[Any] = []
    for note in notes:
        case_id = await written_on(db, note)
        if case_id is None:
            break
        if not folded_id.startswith(case_id):
            continue
        if not found and scoping_verdict(note.reason) != SCOPING_NOT_AFFECTED:
            return []
        found.append(note)
    return found


async def _more_urgent_since(
    db: AsyncSession, case: Any, history: list[Any], merged_at: datetime, severity: str | None, sla: datetime | None
) -> bool:
    """Whether a signal that joined *case* after *merged_at* asks for more than *severity* and *sla*."""
    from app.models.ctem_signal import CtemSignal
    from app.services.ctem.cases import case_severity
    from app.services.ctem.core import clock
    from app.services.ctem.signals import case_link
    from app.services.ctem.signals.case_link import SIGNAL_SOURCE
    from app.services.ctem_case_scoping_origin import event_time

    joined = {e.issue: event_time(e) for e in history if case_link.signal_joined(e) and event_time(e) > merged_at}
    for signal in await db.scalars(select(CtemSignal).where(CtemSignal.case_id == case.id)):
        at = joined.get(f"{SIGNAL_SOURCE}:{signal.id}")
        created = clock.as_utc(signal.created_at)
        if at is None and created is not None and created > merged_at:
            at = created
        if at is None:
            continue
        asked, hours, _ = case_severity.severity_of(signal.decision if isinstance(signal.decision, dict) else None)
        if asked and case_severity.severity_rank(asked) < case_severity.severity_rank(severity):
            return True
        if hours and sla is not None and at + timedelta(hours=hours) < sla:
            return True
    return False


async def _repair_case(db: AsyncSession, case: Any, now: datetime) -> str:
    """Put one case back: ``repaired``, ``changed_since`` or ``not_proven``."""
    from app.models.ctem_case import CtemCaseEvent
    from app.services import ctem_case_due as case_due
    from app.services.ctem.cases import case_merge, scoping_verdicts
    from app.services.ctem.core import clock
    from app.services.ctem.core.system_actor import SYSTEM_ACTOR
    from app.services.ctem.scoping import case_relevance
    from app.services.ctem_case_scoping_origin import MERGED_PREFIX, event_time

    history = list(
        await db.scalars(
            select(CtemCaseEvent).where(CtemCaseEvent.case_id == case.id).order_by(CtemCaseEvent.at.desc())
        )
    )
    note = next((e for e in history if e.kind == "note" and (e.reason or "").startswith(_PRIORITY_NOTE)), None)
    if note is None or case_merge.MERGE_PRIORITY_REASON not in (note.reason or ""):
        return "changed_since"
    taken = taken_values(note.reason)
    merged_at = clock.as_utc(note.at)
    if taken is None or merged_at is None:
        return "not_proven"
    current = {"severity": case.severity, "sla": clock.as_utc(case.sla_due_at)}
    if any(name in taken and current[name] != taken[name][1] for name in current):
        return "changed_since"
    if any(e.kind in ("merge", "split") and event_time(e) > merged_at for e in history):
        return "changed_since"
    severity = taken["severity"][0] if "severity" in taken else case.severity
    sla = taken["sla"][0] if "sla" in taken else current["sla"]
    if await _more_urgent_since(db, case, history, merged_at, severity, sla):
        return "changed_since"
    folded = [str(e.from_value).lower() for e in history if e.kind == "merge" and event_time(e) == merged_at]
    verdicts = [
        e for e in history if e.kind == "note" and scoping_verdicts.scoping_verdict(e.reason) and event_time(e) <= merged_at
    ]
    proven: list[tuple[str, list[Any]]] = []
    for folded_id in folded:
        notes = await not_affected_notes(db, verdicts, folded_id)
        if not notes:
            return "not_proven"
        proven.append((folded_id, notes))
    if not proven:
        return "not_proven"
    for folded_id, notes in proven:
        written = {(n.at, n.actor) for n in notes}
        for event in history:
            record = event.kind in (case_relevance.RELEVANCE_KIND, scoping_verdicts.EXPOSURE_READ_KIND)
            if event in notes or (record and (event.at, event.actor) in written):
                event.from_value = event.from_value or f"{MERGED_PREFIX}{folded_id}"
    lines: list[str] = []
    if "severity" in taken:
        lines.append(f"priority {case.severity} -> {severity}")
        case.severity = severity
    if "due" in taken and taken["due"][1] is not None and clock.as_utc(case.due_at) == taken["due"][1]:
        lines.append(f"due date {taken['due'][1].isoformat()} -> none")
        case.due_at = None
        case.due_set_by = None
    if "sla" in taken and sla is not None:
        lines.append(f"SLA {taken['sla'][1].isoformat()} -> {sla.isoformat()}")
        # The due date goes back with it, and a breach of the false SLA is cleared (#6869).
        case_due.move_sla(case, sla)
    db.add(
        CtemCaseEvent(
            case_id=case.id,
            actor=SYSTEM_ACTOR,
            kind="note",
            at=now,
            reason=f"{_PRIORITY_NOTE}{REPAIR_REASON}: {'; '.join(lines)}",
        )
    )
    return "repaired"


async def repair(db: AsyncSession, *, now: datetime | None = None) -> dict[str, Any]:
    """Put back every open case the rule of this module covers; the counts and the verticals written.

    ``cases`` read, ``repaired``, ``changed_since`` (left: a value moved since) and ``not_proven`` (left: the
    folded case is not shown proven not affected). The caller commits.
    """
    from app.models.ctem_case import OPEN_STATES, CtemCase, CtemCaseEvent
    from app.services.ctem.cases import case_merge

    now = now or datetime.now(UTC)
    totals: dict[str, Any] = {"cases": 0, "repaired": 0, "changed_since": 0, "not_proven": 0}
    verticals: set[str] = set()
    raised = select(CtemCaseEvent.case_id).where(
        CtemCaseEvent.kind == "note",
        CtemCaseEvent.reason.startswith(f"{_PRIORITY_NOTE}{case_merge.MERGE_PRIORITY_REASON}", autoescape=True),
    )
    query = select(CtemCase.id).where(
        CtemCase.id.in_(raised), CtemCase.state.in_(sorted(OPEN_STATES)), CtemCase.demo.is_(False)
    )
    ids: list[uuid.UUID] = list(await db.scalars(query))
    for case_id in ids:
        case = await db.get(CtemCase, case_id, with_for_update=True)
        if case is None or case.state not in OPEN_STATES:
            continue
        totals["cases"] += 1
        outcome = await _repair_case(db, case, now)
        totals[outcome] += 1
        if outcome == "repaired":
            verticals.add(case.vertical)
    await db.flush()
    return {**totals, "verticals": sorted(verticals)}


async def _upgrade_done() -> bool:
    try:
        from app.core.redis import redis_client

        client: Any = await redis_client()
        return bool(await client.exists(UPGRADE_MARKER_KEY))
    except Exception as exc:
        # An unread marker only costs a pass that changes nothing it already put back.
        logger.warning("CTEM merge urgency repair: marker not read (%s)", format_exception_message(exc))
        return False


async def _mark_upgrade_done() -> None:
    try:
        from app.core.redis import redis_client

        client: Any = await redis_client()
        await client.set(UPGRADE_MARKER_KEY, datetime.now(UTC).isoformat())
    except Exception as exc:
        logger.warning("CTEM merge urgency repair: marker not written (%s)", format_exception_message(exc))


async def run_upgrade_repair() -> dict[str, Any]:
    """:func:`repair`, once per repair version, one replica at a time; the cached views dropped after."""
    from app.core.database import async_session

    totals: dict[str, Any] = {"cases": 0, "repaired": 0, "changed_since": 0, "not_proven": 0, "verticals": []}
    try:
        if await _upgrade_done():
            return totals
        async with async_session() as lock_db:
            taken = await lock_db.scalar(
                text("SELECT pg_try_advisory_lock(hashtext(:key))"), {"key": _UPGRADE_LOCK_KEY}
            )
            if not taken:
                return totals
            try:
                async with async_session() as db:
                    totals = await repair(db)
                    await db.commit()
                if totals["repaired"]:
                    from app.services.ctem.cases.view_generation import forget_all_views

                    for vertical in totals["verticals"]:
                        await forget_all_views(vertical)
                await _mark_upgrade_done()
            finally:
                await lock_db.execute(text("SELECT pg_advisory_unlock(hashtext(:key))"), {"key": _UPGRADE_LOCK_KEY})
        logger.warning("CTEM #6450 merge urgency repair at upgrade: %s", totals)
    except Exception as exc:
        logger.error("CTEM merge urgency repair at upgrade not run: %s", format_exception_message(exc))
    return totals


__all__ = ["UPGRADE_REPAIR_VERSION", "repair", "run_upgrade_repair", "taken_values", "written_on"]
