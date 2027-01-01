# SPDX-License-Identifier: Apache-2.0

"""A CTEM case never waits on nobody (#1736).

The case loop runs on events only: an opening, a reopen, an SLA breach, an
OpenAEV result, a ticket done, a gate answered or a reminder the loop armed. A
loop run that ends on a next step written as prose (no gate item, no timer)
leaves the case with nothing that will ever wake it.

Rules here, no model call, run by the scheduled case sweep
(``case_sweep.sweep``):

- A case waits on a person when a needs_human work item keyed ``ctem:...``
  followed by the case id is open (a gate of the case, any prefix). A decision
  a retarget flagged stale (``stale_target``, #3484) waits on nobody: its answer
  is never applied (#3496), so a case whose only decisions are stale is raised
  like any idle case, the backstop of ``ctem_case.retargeted`` (#3882). A decision
  its person answered with a ``keeps_waiting`` option waits on nobody too (#7227):
  the answer started no run, so the stalled run applies it. One blocked on another
  item still waits: the end of that item gives the card back (#5447).
- A case waits on a person too when that person cancelled its remediation
  decision (``ctem:remediation:CASE_ID``) and nothing about the case changed
  since (no validation result, signal, member, retarget, fold, applied change,
  risk record at a new scenario or stage, or reopen, #4312, #6037): the cancel
  holds, so the loop is not re-run to file it again. A card its agent withdrew
  unanswered (#7462) is no such cancel: with nothing filed since, the case waits
  on nobody.
- A case waits on time when a ``ctem-loop-reminder:CASE_ID`` timer (or a
  legacy loop prefix) is armed and due on or before the case's ``sla_due_at``
  (any due time on a case with no SLA, or on a case whose SLA is already past, #6226).
  A reminder due after a future SLA defers the case past its breach: it waits on nobody
  and every stall branch may raise it (#5873).
  The raise names that reminder and the SLA, and it happens once per reminder due time
  and SLA (#6092): the ``stalled`` event records both, so the next window leaves the
  case alone until the reminder is re-armed, the SLA moves or the reminder comes due.
- A ``validating`` case with no open re-test item (``ctem:<fleet>:retest:CASE_ID``)
  that waits on neither is stalled whatever its activity, once per window (#4802),
  after a grace of one window in ``validating`` (#4853): a lost re-test item never
  leaves it silent, and a case whose re-test item is still being filed is not raised.
- An open case that waits on neither, with no case activity for
  :func:`stall_hours`, is stalled: the sweep writes a ``stalled`` case event and
  raises ``ctem_case.stalled``; the fleet that owns the case re-runs its loop.
  The ``stalled`` event is itself activity, so a case still waiting on nobody
  is raised again one stall window later, never every tick.
- A case a loop run is still working waits on that run (#4885): a queued or
  running assignment run ordered by the case id, by one of its ``ctem:`` gate
  keys or by its reminder key (#6505), or a pending background task such a run
  spawned, keeps it out of both branches. Once the run ends with nothing filed,
  the next sweep raises it.
- An open case no loop run worked for :func:`stall_hours`, in its state for as long,
  that waits on neither, is stalled whatever its activity, once per window (#5306):
  a loop run that ended on a refused gate card leaves the case waiting on nobody
  while its signals keep joining it.
- A ``ctem_case.stalled`` event delivered after the stall stopped holding (the
  case gained a gate, a reminder, a re-test item, another loop run, a newer case
  event, or closed) is dropped at run start at zero tokens (:func:`stale_stall`).
"""

from __future__ import annotations

import logging
import os
import uuid
from collections.abc import Callable, Iterable
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from sqlalchemy import BigInteger, ColumnElement, String, and_, cast, exists, extract, func, literal, or_, select
from sqlalchemy import case as sql_case
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import aliased

from app.core.json_sql import when_json_parseable
from app.models.ctem_case import CLOSED_STATES, OPEN_STATES, CtemCase, CtemCaseEvent
from app.services.ctem.cases import cancel_holds, decision_notes, decision_recheck, open_gates, risk_facts
from app.services.ctem.cases import gate_keys as ctem_gate_keys
from app.services.ctem.cases.case_due import SLA_KIND
from app.services.ctem.core import case_header_text
from app.services.ctem.risks import accepted_risks, case_events
from app.services.ctem.scoping import pending_events, stale_decisions

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from app.services.ctem.scoping.pending_events import PendingEvents

#: The platform event a stalled case raises (registered in ``platform_events.PLATFORM_EVENTS``).
CASE_STALLED = "ctem_case.stalled"
#: The case event kind the sweep writes on a stalled case.
STALLED = "stalled"
#: Hours without activity after which an open case that waits on nobody is stalled.
DEFAULT_STALL_HOURS = 6
#: Most stalled cases one sweep raises.
STALL_BATCH = 100
#: The key prefix of a case's remediation decision; a person's cancel of it holds (#4312).
REMEDIATION_KEY_PREFIX = "ctem:remediation:"
#: The timer prefix of the loop (``builtin_agents.CTEM_LOOP_REMINDER_PREFIX``).
REMINDER_PREFIXES: tuple[str, ...] = ("ctem-loop-reminder:",)

#: The orchestration adapter of a background task (``spawn_background_task``) and its in-flight states (#4885).
BACKGROUND_TASK_ADAPTER = "sub_agent"
BACKGROUND_TASK_LIVE_STATES: tuple[str, ...] = ("pending", "running")

#: The case state that waits on a re-test (#4802).
VALIDATING = "validating"
#: The key segment of a fleet's re-test item, ``ctem:<fleet>:retest:<case id>`` (#4802).
RETEST_SEGMENT = ":retest:"

NOBODY = "nobody"
PERSON = "person"
TIME = "time"

#: Longest step a case read serves from a reminder's payload (#4309).
NEXT_CHECK_ACTION_MAX = 200
#: The payload field holding what the loop waits for, written for the person reading the case (#6700).
WAITING_FOR_FIELD = "waiting_for"
#: The payload fields the next check is read from, first readable wins (#4309): the person's sentence, then the
#: step the agent carries out.
NEXT_CHECK_ACTION_FIELDS: tuple[str, ...] = (WAITING_FOR_FIELD, "action", "note", "reason")

#: The lead of the ``from_value`` a ``stalled`` event records for a reminder armed past the SLA (#6092).
LATE_REMINDER_MARKER = "late reminder"

logger = logging.getLogger(__name__)


def stall_hours() -> int:
    """``CTEM_CASE_STALL_HOURS`` (at least 1), else :data:`DEFAULT_STALL_HOURS`."""
    try:
        value = int(os.environ.get("CTEM_CASE_STALL_HOURS") or DEFAULT_STALL_HOURS)
    except ValueError:
        value = DEFAULT_STALL_HOURS
    return max(1, value)


def reminder_keys(case_id: str) -> list[str]:
    """The timer keys that keep *case_id* waiting on time."""
    return [prefix + case_id for prefix in REMINDER_PREFIXES]


async def reminder_change_refusal(db: Any, user: object, key: str | None) -> str | None:
    """Why *user* may not arm, move or cancel the timer *key*, ``None`` when they may.

    A case reminder is part of its case: it takes the right a change of the case takes
    (``access.refusal``), read for the person the turn or run acts for, whatever agent, fleet or
    assignment holds the tool. Any other timer key is not a case's and is never refused here.
    """
    if not key or not key.startswith(REMINDER_PREFIXES):
        return None
    from app.services.ctem.core import access

    return await access.refusal(db, user, write=True)


def waiting_on(case_id: str, gate_keys: Iterable[str], timer_keys: Iterable[str]) -> str:
    """``person`` when an open gate item of the case waits, ``time`` when a reminder is armed, else ``nobody``."""
    if any(key.startswith(ctem_gate_keys.GATE_KEY_PREFIX) and key.endswith(case_id) for key in gate_keys):
        return PERSON
    reminders = set(reminder_keys(case_id))
    if any(key in reminders for key in timer_keys):
        return TIME
    return NOBODY


def cut_text(text: str, limit: int = NEXT_CHECK_ACTION_MAX) -> str:
    """*text* in at most *limit* characters, cut at the end of a sentence, else of a word; an ellipsis says so (#6700)."""
    if len(text) <= limit:
        return text

    room = limit - 2
    ends = [end for end in case_header_text.sentence_ends(text) if end <= room]
    if ends:
        return f"{text[: ends[-1]]} \u2026"
    word = text.rfind(" ", 0, room + 1)
    return text[: word if word > 0 else room].rstrip(" ,:;") + "\u2026"


def reminder_action(payload: object, clean: Callable[[str], str | None] | None = None) -> str | None:
    """What a loop reminder waits for, as a person reads it, capped; ``None`` when the payload says nothing readable.

    ``waiting_for`` is the sentence written for the person (#6700); ``action`` (else ``note``, ``reason``) is
    the step the agent carries out. A field *clean* leaves nothing of falls back to the next one.
    *clean* runs on the whole text BEFORE the cap (#5284): a cap first can cut an id in two and leave a
    fragment no cleaner recognises ("(case -cf50-4999-a896-e789201...").
    """
    if not isinstance(payload, dict):
        return None
    for field in NEXT_CHECK_ACTION_FIELDS:
        value = payload.get(field)
        if not isinstance(value, str) or not value.strip():
            continue
        text: str | None = " ".join(value.split())
        if clean is not None:
            text = clean(text or "")
        if text:
            return cut_text(text)
    return None


def _iso(value: object) -> str | None:
    if isinstance(value, datetime):
        return (value if value.tzinfo else value.replace(tzinfo=UTC)).isoformat()
    return value if isinstance(value, str) and value else None


def next_check_of(
    due_at: object,
    payload: object,
    sla_due_at: object = None,
    clean: Callable[[str], str | None] | None = None,
) -> dict[str, Any] | None:
    """``{kind: "time", due_at, action, after_sla}`` for one armed reminder (#4309); ``None`` without a due time.

    ``after_sla``: the reminder falls after the case's SLA due date, so the deferral lands past the breach.
    """
    due = _iso(due_at)
    if due is None:
        return None
    sla = _iso(sla_due_at)
    after = False
    if sla:
        try:
            after = datetime.fromisoformat(due) > datetime.fromisoformat(sla)
        except ValueError:
            after = False
    return {"kind": TIME, "due_at": due, "action": reminder_action(payload, clean), "after_sla": after}


def _epoch(value: datetime) -> int:
    return int((value if value.tzinfo else value.replace(tzinfo=UTC)).timestamp())


def late_reminder_marker(due_at: datetime, sla_due_at: datetime) -> str:
    """The ``from_value`` of a ``stalled`` event raised over a reminder due after the SLA (#6092).

    The reminder's due time and the SLA in epoch seconds: the same pair on a later window means
    nothing changed, so the case is not raised again (:func:`_late_reminder_raised`, its SQL twin).
    """
    return f"{LATE_REMINDER_MARKER} {_epoch(due_at)} sla {_epoch(sla_due_at)}"


def _epoch_text(column: Any) -> ColumnElement[str]:
    return cast(cast(func.floor(extract("epoch", column)), BigInteger), String)


async def armed_reminders(db: AsyncSession, case_ids: Iterable[object]) -> dict[str, tuple[datetime, dict[str, Any]]]:
    """The earliest armed loop reminder of each case, ``{case id: (due_at, payload)}`` (#4309).

    One query over every reminder prefix of the loop; a case with none is absent.
    """
    from app.models.platform_timer import TIMER_ARMED, PlatformTimer

    ids = sorted({str(cid) for cid in case_ids if cid})
    if not ids:
        return {}
    keys = {key: cid for cid in ids for key in reminder_keys(cid)}
    rows = (
        await db.execute(
            select(PlatformTimer.correlation_key, PlatformTimer.due_at, PlatformTimer.payload).where(
                PlatformTimer.state == TIMER_ARMED,
                PlatformTimer.correlation_key.in_(sorted(keys)),
            )
        )
    ).all()
    found: dict[str, tuple[datetime, dict[str, Any]]] = {}
    for key, due_at, payload in rows:
        cid = keys.get(key)
        if cid is None or not isinstance(due_at, datetime):
            continue
        if cid not in found or due_at < found[cid][0]:
            found[cid] = (due_at, payload if isinstance(payload, dict) else {})
    return found


async def with_next_check(db: AsyncSession, rows: list[dict[str, Any]]) -> None:
    """Add ``next_check`` to each open case row waiting on an armed loop reminder (#4309), in place.

    What a deferred case waits for and when the loop looks again: the reminder's due time and the step it
    carries, next to the gate wait (``waiting_on``). Absent on a case with no armed reminder. A failed read
    leaves the rows as they are: the case read answers without it.
    """
    ids: list[str] = []
    for row in rows:
        try:
            if row.get("id") and row.get("state") in OPEN_STATES:
                ids.append(str(uuid.UUID(str(row["id"]))))
        except (ValueError, TypeError):
            continue
    if not ids:
        return
    try:
        reminders = await armed_reminders(db, ids)
    except Exception:
        logger.warning("CTEM case loop reminders unreadable; the case read answers without them", exc_info=True)
        return
    for row in rows:
        armed = reminders.get(str(row.get("id")))
        if armed is None:
            continue

        # The header draws the step in plain words (#5284): no id, no internal step of the loop, cleaned
        # on the whole text before the cap so no id is cut in two.
        check = next_check_of(armed[0], armed[1], row.get("sla_due_at"), case_header_text.header_text)
        if check is not None:
            row["next_check"] = check


#: #5875: the PIR desk draft approval keys (``opencti_pir_desk.DRAFT_APPROVAL_PREFIX``).
PIR_DESK_DRAFT_KEY_PREFIX = "opencti:pir-desk:approval:draft:"
#: #5875: the PIR desk keys about one threat by construction (a hunt rule's hits, a threat's follow-up).
PIR_DESK_FOLLOWUP_KEY_PREFIX = "opencti:pir-desk:followup:"


def _pir_hunt_card(case_id_text: ColumnElement[str]) -> ColumnElement[bool]:
    """SQL: an open PIR desk card waiting for a person that is a decision of the case (#5875).

    The SQL form of ``gate_order.pir_card_scope`` on the cards naming the case (``ctem_case_id``
    or ``ctem_case_ids``): a card whose ``draft_scope`` says ``hunt``; a legacy follow-up or hits card
    (no ``draft_scope``); a legacy draft card naming exactly one case and exactly one threat. A filing
    card, or a legacy draft serving several cases or threats, never makes the case wait. A payload
    PostgreSQL cannot parse reads as no card (``when_json_parseable``).
    """
    from app.models.work_item import WORK_ITEM_TERMINAL_STATUSES, WorkItem

    payload = WorkItem.payload
    scope = func.lower(func.trim(func.coalesce(payload["draft_scope"].as_string(), "")))
    legacy = scope.not_in((open_gates.PIR_HUNT_SCOPE, open_gates.PIR_FILING_SCOPE))
    case_ids = cast(payload["ctem_case_ids"], JSONB)
    threat_ids = cast(payload["threat_ids"], JSONB)
    # The length of a list, 0 when absent or not a list (jsonb_array_length errors on a scalar).
    cases = sql_case((func.jsonb_typeof(case_ids) == "array", func.jsonb_array_length(case_ids)), else_=0)
    threats = sql_case((func.jsonb_typeof(threat_ids) == "array", func.jsonb_array_length(threat_ids)), else_=0)
    one_case = payload["ctem_case_id"].as_string() == case_id_text
    listed_case = case_ids.op("@>")(func.jsonb_build_array(case_id_text))
    threat = payload["threat_id"].as_string()
    single_case = or_(
        and_(cases == 0, one_case),
        and_(cases == 1, listed_case, or_(payload["ctem_case_id"].as_string().is_(None), one_case)),
    )
    single_threat = or_(
        and_(threat.is_not(None), threats == 0),
        and_(threat.is_(None), threats == 1),
        and_(threat.is_not(None), threats == 1, threat_ids.op("@>")(func.jsonb_build_array(threat))),
    )
    hunt = or_(
        and_(
            WorkItem.correlation_key.like(f"{PIR_DESK_DRAFT_KEY_PREFIX}%"),
            scope == open_gates.PIR_HUNT_SCOPE,
            or_(one_case, listed_case),
        ),
        and_(
            WorkItem.correlation_key.like(f"{PIR_DESK_FOLLOWUP_KEY_PREFIX}%"),
            or_(scope == open_gates.PIR_HUNT_SCOPE, legacy),
            or_(one_case, listed_case),
        ),
        and_(WorkItem.correlation_key.like(f"{PIR_DESK_DRAFT_KEY_PREFIX}%"), legacy, single_case, single_threat),
    )
    return exists().where(
        WorkItem.needs_human.is_(True),
        WorkItem.status.not_in(WORK_ITEM_TERMINAL_STATUSES),
        when_json_parseable(payload, hunt),
    )


def person_is_asked() -> ColumnElement[bool]:
    """SQL: the work item waits for a person's answer, not one answered with "keep waiting" (#7227).

    Such an answer started no run, so the person owes nothing more; an item blocked on another one still waits:
    the end of that item gives the card back (#5447).
    """
    from app.models.work_item import WorkItem
    from app.services.work_item import answered_keeps_waiting_clause

    return and_(
        WorkItem.needs_human.is_(True),
        or_(WorkItem.blocked_on.is_not(None), ~answered_keeps_waiting_clause()),
    )


def _case_card(case_id_text: ColumnElement[str]) -> ColumnElement[bool]:
    """SQL: the work item is an open ``ctem:...<case id>`` decision card the case waits on.

    The one condition of the stall sweep (:func:`_waits_on_someone`) and of what an open case is said to wait
    on (:func:`open_cards`, #7226), so a case the sweep leaves to a person is never listed as waiting on nothing.
    """
    from app.models.work_item import WORK_ITEM_TERMINAL_STATUSES, WorkItem

    stale = WorkItem.payload[decision_recheck.STALE_KEY].as_string()
    outdated = WorkItem.payload[stale_decisions.STALE_EVIDENCE_KEY].as_string()
    return and_(
        # A decision of its own, one grouped with others of the same kind (#2451), or a re-run
        # parked behind the injector fault the person answers first (#4334).
        or_(
            person_is_asked(),
            WorkItem.blocked_reason.like(f"{stale_decisions.GROUPED_REASON_LEAD}%"),
            WorkItem.blocked_reason.like(f"{decision_notes.PARKED_REASON_LEAD}%"),
        ),
        WorkItem.status.not_in(WORK_ITEM_TERMINAL_STATUSES),
        # A decision flagged stale by a retarget is never applied (#3496): nobody waits on it (#3882).
        or_(stale.is_(None), stale != "true"),
        # Nor on one a joined signal outdated (#6580): a close on it is held, so the loop has to run.
        or_(outdated.is_(None), outdated != "true"),
        WorkItem.correlation_key.like(f"{ctem_gate_keys.GATE_KEY_PREFIX}%"),
        WorkItem.correlation_key.like(literal("%", String) + case_id_text),
    )


def _waits_on_someone(case_id_text: ColumnElement[str], now: datetime | None = None) -> ColumnElement[bool]:
    """SQL: an open needs_human ``ctem:`` item of the case, or an armed reminder due by its SLA (``waiting_on`` in SQL).

    Once the SLA is past (``sla_due_at <= now``; *now* defaults to the database clock), any armed reminder is
    a wait (#6226): every due time falls after a breached SLA, so the #5873 bound would raise the case on
    every re-arm, the loop's own answer to the raise.
    """
    from app.models.platform_timer import TIMER_ARMED, PlatformTimer

    gated = exists().where(_case_card(case_id_text))
    # #5875: a PIR desk hunt card is a decision of its hunting case (the rule of ``pir_card_scope``, legacy
    # follow-up and single-threat draft cards included); a filing card never is, so the sweep sees the case.
    hunt_card = _pir_hunt_card(case_id_text)
    reminded = exists().where(
        PlatformTimer.state == TIMER_ARMED,
        or_(*(PlatformTimer.correlation_key == literal(prefix, String) + case_id_text for prefix in REMINDER_PREFIXES)),
        # A reminder due after the case's SLA is no wait (#5873): the stall branches still see the case.
        # After the breach it waits on time whatever its due time (#6226): the breach is already an event.
        or_(
            CtemCase.sla_due_at.is_(None),
            PlatformTimer.due_at <= CtemCase.sla_due_at,
            CtemCase.sla_due_at <= (func.now() if now is None else literal(now)),
        ),
    )
    return or_(gated, hunt_card, reminded, _cancel_holds(case_id_text))


def _late_reminder_raised(case_id_text: ColumnElement[str], now: datetime) -> ColumnElement[bool]:
    """SQL: a ``stalled`` event already names an armed loop reminder of the case still due after its SLA (#6092).

    The marker of :func:`late_reminder_marker` built in SQL from the timer's due time and the case's SLA:
    a re-armed reminder, a moved SLA or a reminder come due no longer matches, so the case is raised again.
    """
    from app.models.platform_timer import TIMER_ARMED, PlatformTimer

    marker = (
        literal(f"{LATE_REMINDER_MARKER} ", String)
        + _epoch_text(PlatformTimer.due_at)
        + literal(" sla ", String)
        + _epoch_text(CtemCase.sla_due_at)
    )
    raised = exists().where(
        CtemCaseEvent.case_id == CtemCase.id,
        CtemCaseEvent.kind == STALLED,
        CtemCaseEvent.from_value == marker,
    )
    return exists().where(
        PlatformTimer.state == TIMER_ARMED,
        or_(*(PlatformTimer.correlation_key == literal(prefix, String) + case_id_text for prefix in REMINDER_PREFIXES)),
        CtemCase.sla_due_at.is_not(None),
        PlatformTimer.due_at > CtemCase.sla_due_at,
        PlatformTimer.due_at > now,
        raised,
    )


def _retest_open(case_id_text: ColumnElement[str]) -> ColumnElement[bool]:
    """SQL: an open ``ctem:<fleet>:retest:<case id>`` item of the case (#4802)."""
    from app.models.work_item import WORK_ITEM_TERMINAL_STATUSES, WorkItem

    return exists().where(
        WorkItem.status.not_in(WORK_ITEM_TERMINAL_STATUSES),
        WorkItem.correlation_key.like(
            literal(f"{ctem_gate_keys.GATE_KEY_PREFIX}%{RETEST_SEGMENT}", String) + case_id_text
        ),
    )


def _run_of_case(run: Any, case_id_text: ColumnElement[str]) -> ColumnElement[bool]:
    """SQL: *run* (an ``AssignmentRun`` alias) works the case (#4885).

    Its ordering key is the case id (the case listener, ``CTEM_CASE_ORDERING_KEY``), a ``ctem:``
    key of the case (the gate-answered listener orders by the gate's key) or a reminder key of the
    case (the reminder listener orders by its timer's key, #6505), or it is a platform event about
    the case (a split batch orders by its batch run).
    """
    from app.services.assignment_dispatch import ORDERING_KEY_CONTEXT

    key = run.trigger_context[ORDERING_KEY_CONTEXT].as_string()
    return or_(
        key == case_id_text,
        key.like(literal(f"{ctem_gate_keys.GATE_KEY_PREFIX}%", String) + case_id_text),
        *(key == literal(prefix, String) + case_id_text for prefix in REMINDER_PREFIXES),
        and_(
            run.trigger_context["object_type"].as_string() == "ctem_case",
            run.trigger_context["object_id"].as_string() == case_id_text,
        ),
    )


def _works_case(
    run: Any, case_id_text: ColumnElement[str], since: datetime, *, exclude_run: uuid.UUID | None = None
) -> ColumnElement[bool]:
    """SQL: *run* (an ``AssignmentRun`` alias) works the case now: queued or working, or a task it spawned is (#4885).

    Only a run created after *since* counts, so a run row a crash left active never holds a case for
    good. *exclude_run*: the run asking; a task it spawned still counts. The runs of the live tasks are
    one subquery that names no case, so a page of cases reads them once (#7226).
    """
    from app.models.orchestration import OrchestrationExecution
    from app.services.assignment_engine import ACTIVE_RUN_STATUSES, QUEUED_RUN_STATUS

    working = run.status.in_((*ACTIVE_RUN_STATUSES, QUEUED_RUN_STATUS))
    if exclude_run is not None:
        working = and_(working, run.id != exclude_run)
    parent_run_id = OrchestrationExecution.payload["parent_run_id"].astext
    tasked = select(parent_run_id).where(
        OrchestrationExecution.adapter == BACKGROUND_TASK_ADAPTER,
        OrchestrationExecution.state.in_(BACKGROUND_TASK_LIVE_STATES),
        parent_run_id.is_not(None),
    )
    return and_(
        run.created_at > since,
        or_(working, cast(run.id, String).in_(tasked)),
        _run_of_case(run, case_id_text),
    )


def _in_flight(
    case_id_text: ColumnElement[str], since: datetime, *, exclude_run: uuid.UUID | None = None
) -> ColumnElement[bool]:
    """SQL: a loop run works the case now, or a background task it spawned is pending (#4885, :func:`_works_case`)."""
    from app.models.assignment import AssignmentRun

    run = aliased(AssignmentRun)
    return exists().where(_works_case(run, case_id_text, since, exclude_run=exclude_run))


async def open_cards(db: AsyncSession, case_ids: Iterable[uuid.UUID]) -> dict[str, datetime | None]:
    """The cases of *case_ids* with an open ``ctem:`` decision card, with the oldest card's date (#7226).

    One statement whatever the number of cases. Read without a viewer's visibility on purpose, as the
    sweep reads it: it says that a decision is waiting, never which one.
    """
    from app.models.work_item import WorkItem

    found = await db.execute(
        select(CtemCase.id, func.min(WorkItem.created_at))
        .join(WorkItem, _case_card(cast(CtemCase.id, String)))
        .where(CtemCase.id.in_(list(case_ids)))
        .group_by(CtemCase.id)
    )
    return {str(case_id): asked for case_id, asked in found.all()}


async def held_cards(db: AsyncSession, case_ids: Iterable[uuid.UUID]) -> dict[str, tuple[datetime, int]]:
    """The cases of *case_ids* with a card whose answer is held (#7417): its date, and how many other cards wait.

    Another card waits when a person still owes its answer, flagged stale or not, or when the sweep waits on it
    (:func:`_case_card`). One statement whatever the number of cases.
    """
    from app.models.work_item import WORK_ITEM_TERMINAL_STATUSES, WorkItem
    from app.services.work_item_held_answer import answer_held_clause, answer_recorded_clause

    case_id_text = cast(CtemCase.id, String)
    held = and_(WorkItem.needs_human.is_(True), answer_held_clause())
    owed = and_(WorkItem.needs_human.is_(True), ~answer_recorded_clause(held_waits=False))
    found = await db.execute(
        select(
            CtemCase.id,
            func.min(WorkItem.created_at).filter(held),
            func.count().filter(~held, or_(owed, _case_card(case_id_text))),
        )
        .join(
            WorkItem,
            and_(
                WorkItem.correlation_key.like(f"{ctem_gate_keys.GATE_KEY_PREFIX}%"),
                WorkItem.correlation_key.like(literal("%", String) + case_id_text),
                WorkItem.status.not_in(WORK_ITEM_TERMINAL_STATUSES),
            ),
        )
        .where(CtemCase.id.in_(list(case_ids)))
        .group_by(CtemCase.id)
        .having(func.count().filter(held) > 0)
    )
    return {str(case_id): (asked, int(others)) for case_id, asked, others in found.all()}


async def working_runs(
    db: AsyncSession, case_ids: Iterable[uuid.UUID], now: datetime | None = None
) -> dict[str, datetime]:
    """The cases of *case_ids* a loop run or its background task works now, with the oldest run's date (#7226).

    One statement whatever the number of cases, by the sweep's own condition (:func:`_works_case`).
    """
    from app.models.assignment import AssignmentRun

    since = (now or datetime.now(UTC)) - timedelta(hours=stall_hours())
    run = aliased(AssignmentRun)
    found = await db.execute(
        select(CtemCase.id, func.min(run.created_at))
        .join(run, _works_case(run, cast(CtemCase.id, String), since))
        .where(CtemCase.id.in_(list(case_ids)))
        .group_by(CtemCase.id)
    )
    return {str(case_id): started for case_id, started in found.all()}


def _newer_than_stall() -> ColumnElement[bool]:
    """SQL: the case has an event newer than its newest ``stalled`` event (#4885)."""
    stalled = aliased(CtemCaseEvent)
    later = aliased(CtemCaseEvent)
    last = (
        select(func.max(stalled.at))
        .where(stalled.case_id == CtemCase.id, stalled.kind == STALLED)
        .correlate(CtemCase)
        .scalar_subquery()
    )
    return exists().where(later.case_id == CtemCase.id, later.kind.not_in((STALLED, SLA_KIND)), later.at > last)


async def stale_stall(
    db: AsyncSession, case_id: uuid.UUID, *, now: datetime | None = None, exclude_run: uuid.UUID | None = None
) -> str | None:
    """Why a delivered ``ctem_case.stalled`` event of *case_id* no longer holds (#4885), else ``None``.

    Read once at the start of the stalled run, before any model call: the case closed, now waits on
    a gate or a reminder, has an open re-test item, another loop run (or its background task) works
    it, or has a case event newer than its ``stalled`` one. A case gone answers ``None``: the run's
    other start checks decide.
    """
    since = (now or datetime.now(UTC)) - timedelta(hours=stall_hours())
    case_id_text = cast(CtemCase.id, String)
    row = (
        await db.execute(
            select(
                CtemCase.state,
                _waits_on_someone(case_id_text, now),
                _retest_open(case_id_text),
                _in_flight(case_id_text, since, exclude_run=exclude_run),
                _newer_than_stall(),
            ).where(CtemCase.id == case_id)
        )
    ).one_or_none()
    if row is None:
        return None
    state, waits, retest, busy, newer = row
    # Each reason ends the sentence "Skipped: the case no longer needs this run, <why>." (#5708).
    if state not in OPEN_STATES:
        return f"it was closed (status: {str(state).replace('_', ' ')})"
    if waits:
        return "it already waits on a gate or a reminder"
    if retest:
        return "its re-test is already open"
    if busy:
        return "another loop run is already working on it"
    if newer:
        return "it changed after it was flagged as stalled"
    return None


def _validating_without_retest(case_id_text: ColumnElement[str], cutoff: datetime) -> ColumnElement[bool]:
    """SQL: a case ``validating`` since *cutoff* or earlier, with no open ``ctem:...:retest:<case id>`` item, not raised since *cutoff* (#4802).

    A lost re-test item (cancelled by another case's close) leaves a validating case silent even
    while its signals keep it active: this raises it once per stall window, never every tick.
    The validation write moves the case to ``validating`` before the re-test item is filed, so a
    case validating for less than one stall window is never raised by this branch (#4853).
    """
    retest = _retest_open(case_id_text)
    raised = exists().where(
        CtemCaseEvent.case_id == CtemCase.id, CtemCaseEvent.kind == STALLED, CtemCaseEvent.at > cutoff
    )
    return and_(CtemCase.state == VALIDATING, CtemCase.state_since <= cutoff, ~retest, ~raised)


def _unworked_since(case_id_text: ColumnElement[str], cutoff: datetime) -> ColumnElement[bool]:
    """SQL: an open case in its state since *cutoff* or earlier, no loop run of it created since *cutoff*, not raised since (#5306).

    A loop run that ends filing nothing (a gate card refused, no reminder armed) leaves the case waiting on
    nobody, but the signals, members and notes that keep joining it are case activity: the idle branch never
    selects it, and nothing wakes it. This branch raises it once per stall window whatever its activity, the
    way a validating case without its re-test item is raised (#4802). A case a run worked in the window, or
    one that entered its state less than one window ago, is never raised by it.
    """
    from app.models.assignment import AssignmentRun

    run = aliased(AssignmentRun)
    worked = exists().where(run.created_at > cutoff, _run_of_case(run, case_id_text))
    raised = exists().where(
        CtemCaseEvent.case_id == CtemCase.id, CtemCaseEvent.kind == STALLED, CtemCaseEvent.at > cutoff
    )
    return and_(CtemCase.state_since <= cutoff, ~worked, ~raised)


def _cancel_holds(case_id_text: ColumnElement[str]) -> ColumnElement[bool]:
    """SQL: a person cancelled the case's remediation decision and no fact changed since (#4312)."""
    from app.models.work_item import WorkItem

    # #6037: a risk record is a fact change at a scenario and stage the case had no earlier record for,
    # the rule of ``risk_facts.last_fact_change``.
    earlier = aliased(CtemCaseEvent)
    priced_before = (
        exists()
        .where(
            earlier.case_id == CtemCaseEvent.case_id,
            earlier.kind == risk_facts.RISK_FACT_KIND,
            earlier.from_value == CtemCaseEvent.from_value,
            earlier.to_value == CtemCaseEvent.to_value,
            earlier.at < CtemCaseEvent.at,
        )
        .correlate(CtemCaseEvent)
    )
    # Two levels deep: the case row and the decision row come from the enclosing queries.
    fact_since = (
        exists()
        .where(
            CtemCaseEvent.case_id == CtemCase.id,
            CtemCaseEvent.at >= WorkItem.completed_at,
            or_(
                CtemCaseEvent.kind.in_(risk_facts.FACT_EVENT_KINDS),
                and_(CtemCaseEvent.kind == risk_facts.RISK_FACT_KIND, ~priced_before),
                and_(
                    CtemCaseEvent.kind == "state",
                    CtemCaseEvent.from_value.in_(CLOSED_STATES),
                    CtemCaseEvent.to_value.in_(OPEN_STATES),
                ),
            ),
        )
        .correlate(CtemCase, WorkItem)
    )
    return (
        exists()
        .where(
            WorkItem.correlation_key == literal(REMEDIATION_KEY_PREFIX, String) + case_id_text,
            WorkItem.status == "cancelled",
            WorkItem.completed_at.is_not(None),
            cancel_holds.persons_cancel(),
            # Nor the end of a card whose accept left a part of the case open (#7465): that part waits on nobody.
            ~accepted_risks.accepted_part(CtemCase.id, WorkItem.id),
            ~fact_since,
        )
        .correlate(CtemCase)
    )


async def sweep_stalled(
    db: AsyncSession, *, events: PendingEvents | None, now: datetime | None = None, actor: str = "system"
) -> int:
    """Raise ``ctem_case.stalled`` on each open case idle past the window that waits on nobody; how many. The caller commits.

    The gate and reminder exclusion runs in the candidate query, before the batch limit, so open cases idle
    behind a gate or a reminder never fill the batch and hide a case that waits on nobody.
    """
    now = now or datetime.now(UTC)
    cutoff = now - timedelta(hours=stall_hours())
    # An SLA date that moved is nobody working the case (#6869).
    recent = exists().where(
        CtemCaseEvent.case_id == CtemCase.id, CtemCaseEvent.kind != SLA_KIND, CtemCaseEvent.at > cutoff
    )
    case_id_text = cast(CtemCase.id, String)
    candidates = (
        (
            await db.execute(
                select(CtemCase)
                .where(
                    CtemCase.state.in_(OPEN_STATES),
                    # A demo case never stalls (#3475).
                    CtemCase.demo.is_(False),
                    or_(
                        and_(CtemCase.updated_at <= cutoff, ~recent),
                        # A validating case with no open re-test item is raised whatever its activity
                        # once it has been validating for one window (#4802, #4853).
                        _validating_without_retest(case_id_text, cutoff),
                        # A case no loop run worked for one window is raised whatever its activity (#5306).
                        _unworked_since(case_id_text, cutoff),
                    ),
                    ~_waits_on_someone(case_id_text, now),
                    # A loop run (or its background task) still working the case is no stall (#4885).
                    ~_in_flight(case_id_text, cutoff),
                    # Raised once already over the same reminder past the same SLA: no new fact (#6092).
                    ~_late_reminder_raised(case_id_text, now),
                )
                .order_by(CtemCase.updated_at.asc())
                .limit(STALL_BATCH)
            )
        )
        .scalars()
        .all()
    )
    # The reminders armed past the SLA of the cases raised (#6092): the reason names them, the event records them.
    timed = [case.id for case in candidates if getattr(case, "sla_due_at", None) is not None]
    reminders: dict[str, tuple[datetime, dict[str, Any]]] = {}
    if timed:
        try:
            reminders = await armed_reminders(db, timed)
        except Exception:
            # A failed read raises the cases as before, with the reason that names no reminder.
            logger.warning("CTEM case loop reminders unreadable; stalled cases raised without them", exc_info=True)
    raised = 0
    for case in candidates:
        idle_since = case.updated_at or case.state_since
        since = idle_since.isoformat() if idle_since else "unknown"
        armed = reminders.get(str(case.id))
        marker: str | None = None
        sla = getattr(case, "sla_due_at", None)
        if armed is not None and sla is not None and _epoch(armed[0]) > _epoch(sla):
            marker = late_reminder_marker(armed[0], sla)
            reason = (
                f"waits on nobody since {since}: no open gate; loop reminder armed for {_iso(armed[0])} "
                f"falls after the SLA {_iso(sla)}"
            )
        else:
            reason = f"waits on nobody since {since}: no open gate, no armed reminder"
        if case.state == VALIDATING:
            reason += ", no open re-test item"
        db.add(case_events.case_event(case.id, actor, STALLED, now, from_value=marker, to_value=NOBODY, reason=reason))
        raised += 1
        if events is not None:
            events.add(
                CASE_STALLED,
                pending_events.case_data(case),
                pending_events.event_id_of(CASE_STALLED, case, now.isoformat()),
            )
            events.frame(case, STALLED, now)
    return raised
