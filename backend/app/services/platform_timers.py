# Copyright (c) 2025-2026 Filigran SAS
#
# This file is part of the XTM One Enterprise Edition ("EE") and is
# licensed under the XTM One Enterprise Edition License (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://github.com/XTM-One-Platform/xtm-one/blob/main/LICENSE
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.

"""Per-object timers: a run arms a date, the platform raises ``timer.due`` then.

A run that must act later on one object (a scheduling thread unanswered after
three business days, a calendar entry at T-60) arms a timer with one tool call
(``arm_timer``) instead of keeping a cron that polls every object. At its due
time the scheduler tick (``autonomous``) raises the ``timer.due`` platform
event; every ``platform_event`` assignment whose filter matches (for example
``{"correlation_key": {"starts_with": "schedule:"}}``) runs once with the
timer's payload.

Rules:

* **One armed timer per (agent, correlation key).** Arming the same key again
  replaces the earlier timer (state ``replaced``), in one transaction under
  the partial unique index ``uq_platform_timers_armed_key``; the answer carries
  the replaced timer (its due time, payload and arming run). ``if_absent``
  refuses instead, showing the armed timer, so a caller can merge rather than
  overwrite.
* **One scope for the three tools (#5995).** The keys of an agent are one
  namespace, the one the unique index enforces: ``arm_timer`` (its replace
  lookup), ``cancel_timer`` and ``list_timers`` read an agent's timers by
  agent, whatever person the arming run acted for, so a run always sees, and
  may cancel, the timer its arm would replace. The person a timer runs for
  still decides who hears it at due time (below). Only ``list_timers`` called
  without an agent reads by person.
* **Unless.** A timer armed with ``unless_work_item_id`` is skipped, never
  fired, when that work item is done or cancelled by its due time; with
  ``unless_shared_state_key``, when that shared-state entry is resolved. Both
  are read as the person the timer runs for.
* **At most once.** :func:`fire_due_timers` re-reads each due row under
  ``FOR UPDATE SKIP LOCKED`` and commits its ``fired`` state, with the event
  id, before raising the event: two scheduler processes never both fire it,
  and a crash after the commit loses one event rather than raising two. The
  event id is the timer id, so the dispatcher's dedupe per (assignment, event)
  holds as well.
* **Durable.** The row lives in Postgres: a rollout between arm and due loses
  nothing; a timer due while no scheduler ran fires on the next tick.
* **No model call** at arm time or at fire time: the event wakes whatever
  assignment subscribes to it.
* **Heard or not.** A key no listener takes would fire into the void: a
  listener is a ``platform_event`` assignment, a task watch or a flow trigger,
  the three subscribers ``platform_events.dispatch_event`` delivers to, each
  tested by its own dispatcher's rule. ``arm_timer`` still arms such a key but
  warns, naming the filters the agent's ``timer.due`` assignments hear
  (:func:`unheard_warning`), and a timer that fires while none of the three
  takes it ends ``fired_unheard`` with a warning log line (the event is still
  raised, its payload unchanged).
* **Whose timer.** A timer of a personal agent is a personal object of the
  person its run acted for: only that person's assignments hear it. A timer of
  a company-managed agent is shared, like that agent's work items: its
  ``timer.due`` carries no ``personal_owner_id``, so the agent's own listeners
  (or its fleet's, ``scope: fleet``) hear it whatever person the arming run
  acted for (#2235). The flag is read at arm and at fire time, so a timer
  armed before #2235 fires under this rule too.
* **A case reminder follows its case.** Arming, moving or cancelling the
  reminder of a CTEM case asks what an update of the case asks, read for the
  person the turn or run acts for, whatever the agent
  (``ctem/reporting/case_reminder.py``): :class:`TimerRefusedError` otherwise,
  nothing written. Every other key is the agent's own.
"""

from __future__ import annotations

import json
import logging
import uuid
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from sqlalchemy import func, select

from app.core.utils import format_exception_message, normalize_correlation_key, safe_uuid
from app.models.platform_timer import (
    TIMER_ARMED,
    TIMER_CANCELLED,
    TIMER_FIRED,
    TIMER_FIRED_UNHEARD,
    TIMER_REPLACED,
    TIMER_SKIPPED,
    TIMER_STATES,
    PlatformTimer,
)

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from app.services.platform_events import Subscription

logger = logging.getLogger(__name__)

#: The platform event a due timer raises.
TIMER_DUE_EVENT = "timer.due"

#: How far ahead a timer may be armed: a timer is not a calendar.
MAX_HORIZON_DAYS = 366

#: The largest payload a timer carries, serialised (it travels in every event).
MAX_PAYLOAD_CHARS = 8_000

#: How many armed timers one agent may hold for one person.
MAX_ARMED_PER_AGENT = 2_000

#: The list states :func:`list_timers` accepts.
LIST_STATES: tuple[str, ...] = ("armed", "ended", "all")

#: How many listener filters an ``arm_timer`` warning names.
MAX_HEARD_FILTERS = 10


class TimerError(ValueError):
    """A timer request refused, with the words the caller is told."""


class TimerRefusedError(TimerError):
    """The acting person may not change the object the timer belongs to; nothing was written."""


class TimerBusyError(TimerError):
    """Another write holds the object the timer belongs to; nothing was written, the call can be made again."""


class TimerExistsError(TimerError):
    """``arm_timer(if_absent=True)`` refused: *existing* is the armed timer of the key."""

    def __init__(self, existing: dict[str, Any]):
        self.existing = existing
        super().__init__(
            f"timer `{existing['correlation_key']}` is already armed, due {existing['due_at']} "
            f"(armed by run {existing.get('run_id') or 'unknown'}, payload "
            f"{json.dumps(existing.get('payload') or {}, default=str)}): if_absent keeps it."
        )


async def _require_change_right(db: AsyncSession, user_id: uuid.UUID, key: str) -> None:
    """Raise :class:`TimerRefusedError` when *user_id* may not change the object the timer *key* belongs to.

    Read in the transaction of the write, before any timer row is locked: the case stays locked until the
    commit, and a merge or a delete of it takes the same order (the case, then its timers).
    :class:`TimerBusyError` when another write holds the case too long.
    """
    from app.services.ctem.reporting import case_reminder

    if not case_reminder.is_reminder(key):
        return
    try:
        reason = await case_reminder.change_refusal(db, user_id, key)
    except Exception as exc:
        await db.rollback()
        busy = await case_reminder.busy_answer(exc, key)
        if busy is None:
            raise
        raise TimerBusyError(busy) from exc
    if reason is not None:
        await db.rollback()
        raise TimerRefusedError(reason)


def parse_due(value: Any, *, now: datetime | None = None) -> datetime:
    """``due_at`` as an aware UTC instant: ISO 8601 with its offset, ahead, within the horizon."""
    text = str(value or "").strip()
    if not text:
        raise TimerError(
            "due_at is required: an ISO 8601 date and time with its offset, e.g. 2026-11-10T09:00:00+01:00."
        )
    if text[-1] in "Zz":
        text = f"{text[:-1]}+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        raise TimerError(f"due_at '{value}' is not an ISO 8601 date and time with its offset.") from None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise TimerError(f"due_at '{value}' has no UTC offset; a time without one is never read as UTC.")
    now = now or datetime.now(UTC)
    at = parsed.astimezone(UTC)
    if at <= now:
        raise TimerError(f"due_at {at.isoformat()} is not in the future (it is now {now.isoformat()}).")
    if at > now + timedelta(days=MAX_HORIZON_DAYS):
        raise TimerError(f"due_at {at.isoformat()} is more than {MAX_HORIZON_DAYS} days ahead.")
    return at


def check_payload(payload: Any) -> dict:
    """The timer's payload: a JSON object within :data:`MAX_PAYLOAD_CHARS`."""
    if payload in (None, ""):
        return {}
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except ValueError:
            raise TimerError("payload must be a JSON object.") from None
    if not isinstance(payload, dict):
        raise TimerError("payload must be a JSON object.")
    try:
        size = len(json.dumps(payload, default=str))
    except (TypeError, ValueError):
        raise TimerError("payload must be JSON-serialisable.") from None
    if size > MAX_PAYLOAD_CHARS:
        raise TimerError(f"payload is {size} characters; a timer carries at most {MAX_PAYLOAD_CHARS}.")
    return payload


def serialize_timer(timer: PlatformTimer) -> dict[str, Any]:
    """A timer as the tools and the run page read it."""

    def _iso(value: datetime | None) -> str | None:
        return value.isoformat() if value is not None else None

    return {
        "id": str(timer.id),
        "correlation_key": timer.correlation_key,
        "due_at": _iso(timer.due_at),
        "state": timer.state,
        "payload": timer.payload or {},
        "unless_work_item_id": str(timer.unless_work_item_id) if timer.unless_work_item_id else None,
        "unless_shared_state_key": timer.unless_shared_state_key,
        "agent_id": str(timer.agent_id),
        "run_id": str(timer.run_id) if timer.run_id else None,
        "outcome": timer.outcome,
        "event_id": timer.event_id,
        "created_at": _iso(timer.created_at),
        "ended_at": _iso(timer.ended_at),
    }


async def arm_timer(
    *,
    user_id: str,
    agent_id: str,
    correlation_key: str,
    due_at: Any,
    payload: Any = None,
    unless_work_item_id: str | None = None,
    unless_shared_state_key: str | None = None,
    run_id: str | uuid.UUID | None = None,
    if_absent: bool = False,
    now: datetime | None = None,
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """Arm (or re-arm) the timer *correlation_key* of *agent_id*; (timer, replaced timer or None).

    The armed timer of the key is looked up by agent, whatever person armed it
    (the unique index's scope). *if_absent*: raise :class:`TimerExistsError`
    with that timer instead of replacing it. The reminder of a case asks for the
    right to change the case first (:class:`TimerRefusedError`).
    """
    from app.core.database import async_session

    uid, aid = safe_uuid(user_id), safe_uuid(agent_id)
    if uid is None or aid is None:
        raise TimerError("a timer needs the person and the agent it runs for.")
    key = normalize_correlation_key(correlation_key)
    if not key:
        raise TimerError("correlation_key is required: the object the timer is about, e.g. schedule:thread-42.")
    at = parse_due(due_at, now=now)
    body = check_payload(payload)
    unless_item = None
    if unless_work_item_id:
        unless_item = safe_uuid(unless_work_item_id)
        if unless_item is None:
            raise TimerError(f"unless_work_item_id '{unless_work_item_id}' is not a work item id.")
    unless_key = normalize_correlation_key(unless_shared_state_key) if unless_shared_state_key else None
    now = now or datetime.now(UTC)
    async with async_session() as db:
        await _require_change_right(db, uid, key)
        previous = (
            await db.execute(
                select(PlatformTimer)
                .where(
                    PlatformTimer.agent_id == aid,
                    PlatformTimer.correlation_key == key,
                    PlatformTimer.state == TIMER_ARMED,
                )
                .with_for_update()
            )
        ).scalar_one_or_none()
        replaced = None
        if previous is not None and if_absent:
            existing = serialize_timer(previous)
            await db.rollback()
            raise TimerExistsError(existing)
        if previous is not None:
            previous.state = TIMER_REPLACED
            previous.ended_at = now
            previous.outcome = "replaced by a new arm_timer on the same correlation_key"
            replaced = serialize_timer(previous)
            # The partial unique index admits the new row only once this one left 'armed'.
            await db.flush()
        else:
            armed = (
                await db.execute(
                    select(func.count(PlatformTimer.id)).where(
                        PlatformTimer.agent_id == aid,
                        PlatformTimer.user_id == uid,
                        PlatformTimer.state == TIMER_ARMED,
                    )
                )
            ).scalar_one()
            if armed >= MAX_ARMED_PER_AGENT:
                await db.rollback()
                raise TimerError(
                    f"this agent already holds {armed} armed timers for this person (at most "
                    f"{MAX_ARMED_PER_AGENT}): cancel the ones no longer needed."
                )
        timer = PlatformTimer(
            id=uuid.uuid4(),
            user_id=uid,
            agent_id=aid,
            run_id=safe_uuid(str(run_id)) if run_id else None,
            correlation_key=key,
            due_at=at,
            payload=body,
            unless_work_item_id=unless_item,
            unless_shared_state_key=unless_key,
            state=TIMER_ARMED,
            created_at=now,
        )
        db.add(timer)
        await db.commit()
        return serialize_timer(timer), replaced


async def cancel_timer(
    *, user_id: str, agent_id: str, correlation_key: str | None = None, timer_id: str | None = None
) -> dict[str, Any] | None:
    """Cancel the armed timer of *agent_id* named by key or id; ``None`` when there is none.

    Read by agent, whatever person armed it: the timer ``arm_timer`` would
    replace is the one this cancels (#5995). *user_id* is the person acting: the
    reminder of a case asks for their right to change the case, named by key or
    by id (:class:`TimerRefusedError`).
    """
    from app.core.database import async_session

    uid, aid = safe_uuid(user_id), safe_uuid(agent_id)
    if uid is None or aid is None:
        return None
    clauses = [PlatformTimer.agent_id == aid, PlatformTimer.state == TIMER_ARMED]
    if timer_id:
        tid = safe_uuid(timer_id)
        if tid is None:
            return None
        clauses.append(PlatformTimer.id == tid)
        async with async_session() as db:
            key = (await db.execute(select(PlatformTimer.correlation_key).where(*clauses))).scalar_one_or_none()
        if key is None:
            return None
    else:
        key = normalize_correlation_key(correlation_key)
        if not key:
            raise TimerError("name the timer to cancel: its correlation_key or its timer_id.")
    # The key that is checked: a merge may move a reminder to another case after the read by id.
    clauses.append(PlatformTimer.correlation_key == key)
    async with async_session() as db:
        await _require_change_right(db, uid, key)
        timer = (await db.execute(select(PlatformTimer).where(*clauses).with_for_update())).scalar_one_or_none()
        if timer is None:
            await db.rollback()
            return None
        timer.state = TIMER_CANCELLED
        timer.ended_at = datetime.now(UTC)
        timer.outcome = "cancelled"
        await db.commit()
        return serialize_timer(timer)


async def list_timers(
    *,
    user_id: str,
    agent_id: str | None = None,
    run_id: str | None = None,
    state: str = "armed",
    key_prefix: str | None = None,
    limit: int = 50,
) -> list[dict[str, Any]]:
    """The timers of *agent_id* (or of one run of it), soonest due first for the armed ones.

    With *agent_id*, every timer of that agent whatever person armed it, the
    scope ``arm_timer`` replaces in (#5995); without, the timers of *user_id*.
    """
    from app.core.database import async_session

    if state not in LIST_STATES:
        raise TimerError(f"state must be one of {', '.join(LIST_STATES)}.")
    uid = safe_uuid(user_id)
    if uid is None:
        return []
    if agent_id:
        aid = safe_uuid(agent_id)
        if aid is None:
            return []
        query = select(PlatformTimer).where(PlatformTimer.agent_id == aid)
    else:
        query = select(PlatformTimer).where(PlatformTimer.user_id == uid)
    if run_id:
        rid = safe_uuid(run_id)
        if rid is None:
            return []
        query = query.where(PlatformTimer.run_id == rid)
    if state == "armed":
        query = query.where(PlatformTimer.state == TIMER_ARMED).order_by(PlatformTimer.due_at.asc())
    else:
        if state == "ended":
            query = query.where(PlatformTimer.state != TIMER_ARMED)
        query = query.order_by(PlatformTimer.created_at.desc())
    # The prefix is read like the key it matches: arm_timer stores the key stripped and cut
    # at CORRELATION_KEY_MAX_LENGTH, so an unnormalized prefix (a long base64 id, a stray
    # space) would miss a timer the same key re-arms. LIKE wildcards match literally.
    key_prefix = normalize_correlation_key(key_prefix)
    if key_prefix:
        escaped = key_prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        query = query.where(PlatformTimer.correlation_key.like(f"{escaped}%", escape="\\"))
    query = query.limit(max(1, min(int(limit or 50), 200)))
    async with async_session() as db:
        rows = (await db.execute(query)).scalars().all()
    return [serialize_timer(row) for row in rows]


async def unless_reason(timer: PlatformTimer) -> str | None:
    """Why *timer* must be skipped (its ``unless`` condition met), ``None`` when it fires."""
    from app.models.shared_state import SHARED_STATE_RESOLVED_STATUS
    from app.models.work_item import WORK_ITEM_TERMINAL_STATUSES

    if timer.unless_work_item_id is not None:
        from app.services.work_item import get_work_item

        item = await get_work_item(str(timer.unless_work_item_id), user_id=str(timer.user_id))
        if item is not None and item.get("status") in WORK_ITEM_TERMINAL_STATUSES:
            return f"unless: work item {timer.unless_work_item_id} is {item.get('status')}"
    if timer.unless_shared_state_key:
        from app.services.shared_state import get_state

        entry = await get_state(user_id=str(timer.user_id), key=timer.unless_shared_state_key)
        if entry is not None and entry.get("status") == SHARED_STATE_RESOLVED_STATUS:
            return f"unless: shared state {timer.unless_shared_state_key} is resolved"
    return None


async def agent_is_company_managed(agent_id: str) -> bool:
    """Whether *agent_id* is company-managed: its timers are shared, not personal (#2235).

    ``False`` when it cannot be read: the timer then stays personal, the rule before #2235.
    """
    aid = safe_uuid(agent_id)
    if aid is None:
        return False
    from app.core.database import async_session
    from app.models.agent import Agent

    try:
        async with async_session() as db:
            value = (await db.execute(select(Agent.is_company_managed).where(Agent.id == aid))).scalar_one_or_none()
    except Exception as exc:
        logger.warning("Timer agent %s: company-managed flag unreadable: %s", agent_id, format_exception_message(exc))
        return False
    return bool(value)


def _due_data(
    *,
    timer_id: str,
    correlation_key: str,
    due_at: str | None,
    payload: Mapping[str, Any] | None,
    run_id: str | None,
    agent_id: str,
    user_id: str,
    shared: bool = False,
) -> dict[str, Any]:
    return {
        "timer_id": timer_id,
        "correlation_key": correlation_key,
        "due_at": due_at,
        "payload": dict(payload or {}),
        "armed_by_run_id": run_id,
        "agent_id": agent_id,
        "participant_agent_ids": [agent_id],
        "object_type": "timer",
        "object_id": timer_id,
        "user_id": user_id,
        # A personal agent's timer is a personal object of the person it runs for; a
        # company-managed agent's timer is shared, as its work items are (#2235).
        "personal_owner_id": None if shared else user_id,
    }


def timer_due_data(timer: PlatformTimer, *, shared: bool = False) -> dict[str, Any]:
    """The payload of the ``timer.due`` event raised by *timer*; *shared*: its agent is company-managed."""
    return _due_data(
        shared=shared,
        timer_id=str(timer.id),
        correlation_key=timer.correlation_key,
        due_at=timer.due_at.isoformat(),
        payload=timer.payload,
        run_id=str(timer.run_id) if timer.run_id else None,
        agent_id=str(timer.agent_id),
        user_id=str(timer.user_id),
    )


async def timer_listeners(data: Mapping[str, Any]) -> tuple[list[Subscription], list[Subscription]]:
    """The ``timer.due`` assignments in scope of the timer *data* is about, then those that take it.

    *data* is a ``timer.due`` payload (:func:`timer_due_data`). Scope and filter
    are tested exactly as :func:`platform_events.dispatch_event` tests them.
    """
    from app.services import platform_events

    event = {**dict(data), "event": TIMER_DUE_EVENT}
    subscriptions = await platform_events.live_subscriptions(TIMER_DUE_EVENT)
    in_scope = [sub for sub in subscriptions if platform_events.in_scope(sub, event)]
    taking = [sub for sub in in_scope if platform_events.mismatch_reason(sub, TIMER_DUE_EVENT, event) is None]
    return in_scope, taking


async def other_listeners(data: Mapping[str, Any]) -> list[str]:
    """The task watches and flows that take the ``timer.due`` *data* is about, as ``kind id`` lines.

    :func:`platform_events.dispatch_event` delivers every event to them as well
    as to the assignments; each is tested by its own dispatcher's rule
    (``platform_event_task_watches.watches_taking``,
    ``flow_triggers.flows_taking_platform_event``). Raises when they cannot be read.
    """
    from app.services.flow_triggers import flows_taking_platform_event
    from app.services.platform_event_task_watches import watches_taking

    event = {**dict(data), "event": TIMER_DUE_EVENT}
    watches = await watches_taking(TIMER_DUE_EVENT, event)
    flows = await flows_taking_platform_event(TIMER_DUE_EVENT, event)
    return [f"task watch {w.id}" for w in watches] + [f"flow {f}" for f in flows]


async def _taken(data: Mapping[str, Any]) -> tuple[list[Subscription], bool, list[str]]:
    """Who hears the timer *data* is about, judged for the ARMING agent (#1574).

    Returns the arming agent's own assignments in scope, whether a listener of
    its own takes the key (its assignments, or a task watch or flow, which run
    on its behalf), and the ids of the OTHER agents whose assignments take it
    (a fleet-scoped listener of a sibling hears the event, but nothing of the
    arming agent runs).
    """
    agent_id = str(data.get("agent_id") or "")
    in_scope, taking = await timer_listeners(data)
    own_scope = [sub for sub in in_scope if str(sub.agent_id) == agent_id]
    own = any(str(sub.agent_id) == agent_id for sub in taking)
    foreign = list(dict.fromkeys(str(sub.agent_id) for sub in taking if str(sub.agent_id) != agent_id))
    if not own:
        own = bool(await other_listeners(data))
    return own_scope, own, foreign


async def agent_names(agent_ids: list[str]) -> list[str]:
    """The names of *agent_ids*, in order; an id stays as is when its name cannot be read."""
    if not agent_ids:
        return []
    from app.core.database import async_session
    from app.models.agent import Agent

    try:
        async with async_session() as db:
            rows = (
                await db.execute(select(Agent.id, Agent.name).where(Agent.id.in_([uuid.UUID(a) for a in agent_ids])))
            ).all()
    except Exception as exc:
        logger.warning("Timer listeners: agent names unreadable: %s", format_exception_message(exc))
        return list(agent_ids)
    names = {str(row[0]): row[1] for row in rows}
    return [names.get(a) or a for a in agent_ids]


def _names_text(names: list[str]) -> str:
    shown = ", ".join(names[:MAX_HEARD_FILTERS])
    more = f" and {len(names) - MAX_HEARD_FILTERS} more" if len(names) > MAX_HEARD_FILTERS else ""
    return f"{shown}{more}"


async def user_emails(user_ids: list[str]) -> list[str]:
    """The emails of *user_ids*, in order; an id stays as is when its email cannot be read."""
    if not user_ids:
        return []
    from app.core.database import async_session
    from app.models.user import User

    wanted = [u for u in (safe_uuid(x) for x in user_ids) if u is not None]
    try:
        async with async_session() as db:
            rows = (await db.execute(select(User.id, User.email).where(User.id.in_(wanted)))).all()
    except Exception as exc:
        logger.warning("Timer listeners: owner emails unreadable: %s", format_exception_message(exc))
        return list(user_ids)
    emails = {str(row[0]): row[1] for row in rows}
    return [emails.get(u) or u for u in user_ids]


async def _other_owners(data: Mapping[str, Any]) -> list[str]:
    """The owners of the arming agent's ``timer.due`` assignments that take the key but belong to another person.

    Read for the warning only: the scope test again with the personal owner
    dropped, so the arming agent learns that its listener exists and why it is
    not heard, instead of reading that it has none (#2235).
    """
    owner = str(data.get("personal_owner_id") or "")
    if not owner:
        return []
    agent_id = str(data.get("agent_id") or "")
    _in_scope, taking = await timer_listeners({**dict(data), "personal_owner_id": None})
    return list(
        dict.fromkeys(
            str(sub.user_id)
            for sub in taking
            if str(sub.agent_id) == agent_id and sub.user_id is not None and str(sub.user_id) != owner
        )
    )


def _filter_text(flt: Mapping[str, Any]) -> str:
    if not flt:
        return "every key (no filter)"
    text = json.dumps(flt, sort_keys=True, default=str)
    return text if len(text) <= 160 else f"{text[:159]}…"


async def unheard_warning(timer: Mapping[str, Any], *, user_id: str) -> str | None:
    """The warning for an armed *timer* (as :func:`serialize_timer` writes it) no listener takes, else ``None``.

    ``None`` too when the listeners cannot be read: a warning is advice, never
    a reason to refuse or fail the arm.
    """
    data = _due_data(
        timer_id=str(timer.get("id") or ""),
        correlation_key=str(timer.get("correlation_key") or ""),
        due_at=timer.get("due_at"),
        payload=timer.get("payload") or {},
        run_id=timer.get("run_id"),
        agent_id=str(timer.get("agent_id") or ""),
        user_id=str(user_id),
        shared=await agent_is_company_managed(str(timer.get("agent_id") or "")),
    )
    try:
        in_scope, taken, foreign = await _taken(data)
        other_owners = [] if (taken or foreign) else await _other_owners(data)
    except Exception as exc:
        logger.warning("Timer listeners of %s unreadable: %s", data["correlation_key"], format_exception_message(exc))
        return None
    if taken:
        return None
    key = data["correlation_key"]
    if other_owners:
        acting, owners = await user_emails([str(user_id)]), await user_emails(other_owners)
        return (
            f"Warning: the {TIMER_DUE_EVENT} assignment of this agent that takes `{key}` belongs to "
            f"{_names_text(owners)}, but this timer runs for {acting[0]}: a personal agent's timer reaches only "
            f"the assignments of the person its run acts for, so nothing runs at due time and the timer ends "
            f"{TIMER_FIRED_UNHEARD}. Arm it from a run acting for the assignment's owner, or give that person "
            f"a {TIMER_DUE_EVENT} assignment of their own."
        )
    if foreign:
        names = _names_text(await agent_names(foreign))
        return (
            f"Warning: only another agent hears `{key}` ({names}): nothing of yours runs at due time, and "
            f"each fire starts a run of theirs. Re-arm it under a prefix one of your own {TIMER_DUE_EVENT} "
            "assignments takes, never under another agent's prefix."
        )
    if not in_scope:
        heard = (
            f"this agent has no enabled platform_event assignment on {TIMER_DUE_EVENT} for this person, so no "
            "key is heard by an assignment"
        )
    else:
        filters = list(dict.fromkeys(_filter_text(sub.filter) for sub in in_scope))
        shown = ", ".join(f"`{text}`" for text in filters[:MAX_HEARD_FILTERS])
        more = f" and {len(filters) - MAX_HEARD_FILTERS} more" if len(filters) > MAX_HEARD_FILTERS else ""
        heard = f"the {TIMER_DUE_EVENT} assignments of this agent hear: {shown}{more}"
    return (
        f"Warning: no {TIMER_DUE_EVENT} listener (assignment, task watch or flow) takes `{key}` now: if none "
        f"takes it when it fires, nothing runs and the timer ends {TIMER_FIRED_UNHEARD}; {heard}. Re-arm it "
        f"under a key a listener takes, or add a platform_event assignment on {TIMER_DUE_EVENT} whose filter "
        "takes it."
    )


async def _heard(timer: PlatformTimer, data: Mapping[str, Any]) -> tuple[bool, list[str]]:
    """Whether a listener of the arming agent takes *timer*'s ``timer.due``, and the other agents that do.

    ``(True, [])`` when that cannot be read: never record a fire as unheard on a guess.
    """
    try:
        _in_scope, taken, foreign = await _taken(data)
    except Exception as exc:
        logger.warning("Timer %s: listeners unreadable: %s", timer.id, format_exception_message(exc))
        return True, []
    return taken, foreign


async def fire_due_timers(*, now: datetime | None = None, limit: int = 200) -> int:
    """Fire (or skip) every armed timer due by *now*; how many raised ``timer.due``.

    One transaction per timer: the row is re-read under ``FOR UPDATE SKIP
    LOCKED``, its ``unless`` checked, its end state committed, and only then
    the event raised (at most once).
    """
    from app.core.database import async_session
    from app.services.platform_events import publish

    now = now or datetime.now(UTC)
    fired = 0
    async with async_session() as db:
        ids = (
            (
                await db.execute(
                    select(PlatformTimer.id)
                    .where(PlatformTimer.state == TIMER_ARMED, PlatformTimer.due_at <= now)
                    .order_by(PlatformTimer.due_at.asc())
                    .limit(max(int(limit), 1))
                )
            )
            .scalars()
            .all()
        )
        for timer_id in ids:
            try:
                timer = (
                    await db.execute(
                        select(PlatformTimer)
                        .where(PlatformTimer.id == timer_id, PlatformTimer.state == TIMER_ARMED)
                        .with_for_update(skip_locked=True)
                    )
                ).scalar_one_or_none()
                if timer is None:
                    await db.rollback()
                    continue
                reason = await unless_reason(timer)
                timer.ended_at = now
                if reason is not None:
                    timer.state = TIMER_SKIPPED
                    timer.outcome = reason
                    await db.commit()
                    continue
                data = timer_due_data(timer, shared=await agent_is_company_managed(str(timer.agent_id)))
                heard, foreign = await _heard(timer, data)
                timer.event_id = str(timer.id)
                if heard:
                    timer.state = TIMER_FIRED
                    timer.outcome = f"{TIMER_DUE_EVENT} raised"
                elif foreign:
                    # Delivered to the other agents as before; the arming agent ran nothing.
                    timer.state = TIMER_FIRED
                    timer.outcome = (
                        f"{TIMER_DUE_EVENT} raised, heard only by other agents "
                        f"({_names_text(await agent_names(foreign))}): nothing of the arming agent ran"
                    )
                else:
                    timer.state = TIMER_FIRED_UNHEARD
                    timer.outcome = (
                        f"{TIMER_DUE_EVENT} raised, but no platform_event assignment, task watch or flow "
                        "takes it: nothing hears this correlation_key, so no run started"
                    )
                await db.commit()
                if not heard and not foreign:
                    logger.warning(
                        "Timer %s of agent %s fired unheard: no %s assignment, task watch or flow takes "
                        "correlation_key %r",
                        timer.id,
                        timer.agent_id,
                        TIMER_DUE_EVENT,
                        timer.correlation_key,
                    )
            except Exception as exc:
                logger.warning("Timer %s not fired: %s", timer_id, format_exception_message(exc))
                await db.rollback()
                continue
            await publish(TIMER_DUE_EVENT, data, event_id=str(timer_id))
            fired += 1
    return fired


__all__ = [
    "LIST_STATES",
    "MAX_ARMED_PER_AGENT",
    "MAX_HEARD_FILTERS",
    "MAX_HORIZON_DAYS",
    "MAX_PAYLOAD_CHARS",
    "TIMER_DUE_EVENT",
    "TIMER_STATES",
    "TimerError",
    "TimerExistsError",
    "agent_names",
    "arm_timer",
    "cancel_timer",
    "check_payload",
    "fire_due_timers",
    "list_timers",
    "parse_due",
    "serialize_timer",
    "timer_due_data",
    "timer_listeners",
    "unheard_warning",
    "unless_reason",
]
