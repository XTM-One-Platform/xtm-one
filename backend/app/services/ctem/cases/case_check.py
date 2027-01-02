# SPDX-License-Identifier: Apache-2.0

"""A check of one open case that a person asks for (#7377).

The recompute of the cases stays automatic; a person may ask for a check of one open case instead of waiting
for its planned date. The ask is the loop's own (``loop_requests.request_loop``) with its own event,
``ctem_case.check_requested``, heard by the "Case check requested" automation of the fleet that owns the case.

- What the run may do is held by the server (:mod:`case_check_limit`, ``services/run_limits.py``).
- The planned next check is never written by a check: the run arms and cancels no timer.
- When the run starts, the platform reads the control of a control case live, past the kept read
  (:func:`start`). The run then reads the open devices of the case and records what it read
  (:func:`record_result`): the time of the read must be after the ask, and a failed read carries no device.
- A run that ends without a result is recorded as failed (:func:`finish`); one that never answers reads as
  failed after :data:`ANSWER_WITHIN` (:func:`check_view`).

History rows: the ask is a ``loop_requested`` row to :data:`~loop_requests.CHECK`; the platform's read and the
result are ``case_check`` rows, to ``source_read``, ``read`` or ``failed``, their facts as JSON in ``evidence``.
"""

from __future__ import annotations

import json
import logging
import uuid
from collections.abc import Callable, Iterable, Mapping
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ctem_case import OPEN_STATES, CtemCase
from app.services.ctem.assets import asset_keys, case_devices, live_devices
from app.services.ctem.cases import case_routing, control_cases, control_members, source_control_reads
from app.services.ctem.cases import cases as rules
from app.services.ctem.core import clock
from app.services.ctem.core.system_actor import SYSTEM_ACTOR
from app.services.ctem.risks import case_events
from app.services.ctem.scoping import case_history, loop_requests
from app.services.run_limits import RunLimit, current_limit

logger = logging.getLogger(__name__)

#: The kind of the run limit a check runs under (``run_limits.POLICIES``).
LIMIT_KIND = "ctem_case_check"

#: The history kind of what a check read.
CASE_CHECK = "case_check"
#: Its ``to_value``: the platform's own live read of the control, then the result of the check.
SOURCE_READ = "source_read"
READ = "read"
FAILED = "failed"

#: A check with no result this long after the ask reads as failed.
ANSWER_WITHIN = timedelta(minutes=30)

#: How far ahead of the platform's clock a source's own read time may be.
CLOCK_SKEW = timedelta(minutes=2)

SOURCE_MAX = 120
SUMMARY_MAX = 500
DEVICES_MAX = 2000

#: Why a check cannot be asked now, as the case page reads it.
RUNNING = "running"
RECENT = "recent"
NO_FLEET = "no_fleet"
NO_AUTOMATION = "no_automation"

#: The same reasons in words, for the refusal of the route.
UNAVAILABLE_WORDS: dict[str, str] = {
    RUNNING: "A check of this case is already running",
    RECENT: "A check or a loop run was asked for on this case in the last 10 minutes: try again shortly",
    NO_FLEET: "No active fleet runs this case: an administrator enables one in Fleets",
    NO_AUTOMATION: f"The fleet that runs this case has no enabled automation on {loop_requests.CASE_CHECK_REQUESTED}",
}


def _latest(history: Iterable[Any], wanted: Callable[[Any], bool]) -> Any:
    newest: tuple[datetime, Any] | None = None
    for event in history:
        at = clock.as_utc(getattr(event, "at", None))
        if at is not None and wanted(event) and (newest is None or at >= newest[0]):
            newest = (at, event)
    return newest[1] if newest is not None else None


def newest_ask(history: Iterable[Any]) -> Any:
    """The history row of the newest check asked on the case, ``None`` when none was."""
    return _latest(history, loop_requests.is_check_request)


def newest_result(history: Iterable[Any], since: datetime | None) -> Any:
    """The history row of the newest result recorded at or after *since*."""
    return _latest(
        history,
        lambda e: (
            getattr(e, "kind", None) == CASE_CHECK
            and getattr(e, "to_value", None) in (READ, FAILED)
            and (since is None or (clock.as_utc(e.at) or since) >= since)
        ),
    )


def facts_of(row: Any) -> dict[str, Any]:
    """The facts a ``case_check`` row keeps, empty when unreadable."""
    try:
        value = json.loads(getattr(row, "evidence", None) or "{}")
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


def proves_recovery(history: Iterable[Any]) -> bool:
    """Whether the running check read every open device of the case and found none open."""
    rows = list(history)
    ask = newest_ask(rows)
    result = newest_result(rows, clock.as_utc(ask.at)) if ask is not None else None
    if result is None or result.to_value != READ:
        return False
    facts = facts_of(result)
    # A case whose devices are not all known, or that names none, is never proven by this read.
    return (
        facts.get("devices_open") == 0
        and bool(facts.get("devices_read"))
        and facts.get("devices_not_read") == 0
        and facts.get("devices_known") is True
    )


def hand_over_window(history: Iterable[Any], agent_id: str) -> timedelta:
    """The window a loop request of *agent_id* is refused in: none for the first hand-over of a check."""
    limit = current_limit()
    if limit is None or limit.kind != LIMIT_KIND:
        return loop_requests.LOOP_REQUEST_WINDOW
    rows = list(history)
    ask = newest_ask(rows)
    handed = ask is not None and any(
        loop_requests.is_loop_request(e) and e.actor == agent_id and e.at >= ask.at for e in rows
    )
    return loop_requests.LOOP_REQUEST_WINDOW if handed else timedelta(0)


# -- asking ----------------------------------------------------------------------


async def unavailable_now(
    db: AsyncSession,
    case: CtemCase,
    history: list[Any],
    now: datetime,
    fleets: list[case_routing.CaseFleet] | None = None,
) -> dict[str, Any] | None:
    """Why no check can be asked on the open *case* now: ``{reason, until}``, ``None`` when one can.

    *fleets* is ``case_routing.case_fleets`` when the caller read it already (#6303).
    """
    view = _state(history, now)
    if view is not None and view["state"] == RUNNING:
        return {"reason": RUNNING, "until": None}
    asked = loop_requests.recent_loop_request(history, now, checks=True)
    if asked is not None:
        return {"reason": RECENT, "until": (asked + loop_requests.LOOP_REQUEST_WINDOW).isoformat()}
    fleet = case_routing.owner_fleet(
        case.trigger_path, await case_routing.case_fleets(db) if fleets is None else fleets
    )
    if fleet is None:
        return {"reason": NO_FLEET, "until": None}
    if not await _hears_checks(db, uuid.UUID(fleet.fleet_id)):
        return {"reason": NO_AUTOMATION, "until": None}
    return None


async def _hears_checks(db: AsyncSession, fleet_id: uuid.UUID) -> bool:
    """Whether a home member of the fleet has an enabled automation on the check event."""
    from app.models.assignment import Assignment
    from app.models.fleet import FLEET_ROLE_MEMBER, FleetMember

    rows = await db.execute(
        select(Assignment.trigger_config)
        .join(FleetMember, FleetMember.agent_id == Assignment.agent_id)
        .where(
            FleetMember.fleet_id == fleet_id,
            FleetMember.role == FLEET_ROLE_MEMBER,
            Assignment.trigger_type == "platform_event",
            Assignment.enabled.is_(True),
        )
    )
    configs: list[Any] = list(rows.scalars().all())
    return any(_subscribes(config) for config in configs)


def _subscribes(trigger_config: Any) -> bool:
    event = trigger_config.get("event") if isinstance(trigger_config, Mapping) else None
    return loop_requests.CASE_CHECK_REQUESTED in (event if isinstance(event, list) else [event])


# -- the page --------------------------------------------------------------------


def _state(history: Iterable[Any], now: datetime) -> dict[str, Any] | None:
    rows = list(history)
    ask = newest_ask(rows)
    if ask is None:
        return None
    asked_at = clock.as_utc(ask.at) or now
    view: dict[str, Any] = {"state": RUNNING, "requested_at": asked_at.isoformat()}
    result = newest_result(rows, asked_at)
    if result is not None:
        facts = facts_of(result)
        return {
            **view,
            "state": result.to_value,
            "summary": result.reason if facts.get("source") else None,
            **{
                key: facts.get(key) for key in ("source", "read_at", "devices_read", "devices_open", "devices_not_read")
            },
        }
    return {**view, "state": FAILED} if now - asked_at >= ANSWER_WITHIN else view


async def check_view(
    db: AsyncSession,
    case: CtemCase,
    history: list[Any],
    now: datetime,
    fleets: list[case_routing.CaseFleet] | None = None,
) -> dict[str, Any]:
    """The check of *case* as its page draws it: the last one, and why none can be asked now if so."""
    last = _state(history, now)
    if case.state not in OPEN_STATES:
        return {"last": last, "unavailable": None}
    return {"last": last, "unavailable": await unavailable_now(db, case, history, now, fleets)}


# -- the run ---------------------------------------------------------------------


def limit_of_run(run: Any, assignment: Any) -> RunLimit | None:
    """The limit of a run of an automation that hears the check event, ``None`` for any other run.

    A run of that automation started otherwise (by hand, by another agent) is about no case: it is held to the
    same limit with no case it may write on.
    """
    if not _subscribes(getattr(assignment, "trigger_config", None)):
        return None
    return RunLimit(LIMIT_KIND, checked_case_id(run) or "")


def checked_case_id(run: Any) -> str | None:
    """The case the check event that started *run* names, from the context the server wrote."""
    context = getattr(run, "trigger_context", None)
    if not isinstance(context, dict) or context.get("event") != loop_requests.CASE_CHECK_REQUESTED:
        return None
    return str(context.get("object_id") or "") or None


async def _checked_case(db: AsyncSession, run: Any) -> tuple[CtemCase, list[Any]] | None:
    try:
        case_id = uuid.UUID(checked_case_id(run) or "")
    except ValueError:
        return None
    case = await db.get(CtemCase, case_id)
    if case is None:
        return None
    return case, (await case_history.events_of(db, [case.id])).get(case.id, [])


async def start(run: Any) -> None:
    """Read the control of the checked case live and write what the source answered. Never raises.

    Once per ask: a resumed run finds the row. A case with no control the platform reads itself writes nothing.
    """
    if checked_case_id(run) is None:
        return
    from app.core.database import async_session

    try:
        async with async_session() as db:
            found = await _checked_case(db, run)
            if found is None:
                return
            case, history = found
            ask, key = newest_ask(history), control_cases.control_case_key(case)
            if ask is None or key is None or case.state not in OPEN_STATES:
                return
            if any(e.kind == CASE_CHECK and e.to_value == SOURCE_READ and e.at >= ask.at for e in history):
                return
            for control in control_members.read_keys(key):
                answer = await source_control_reads.read_source(db, control, fresh=True)
                if answer is None or answer.pending:
                    continue
                if answer.lookback_days:
                    stale_days = await live_devices.stale_after_days(db, case.organization_id)
                    answer = source_control_reads.within_threshold(answer, control, stale_days, now=datetime.now(UTC))
                facts: dict[str, Any] = {
                    "source": source_control_reads.SOURCE_LABEL,
                    "read_at": answer.tried_at,
                    "read": answer.read,
                }
                if answer.read:
                    facts["devices_listed"] = answer.listed
                db.add(
                    case_events.case_event(
                        case.id,
                        SYSTEM_ACTOR,
                        CASE_CHECK,
                        datetime.now(UTC),
                        to_value=SOURCE_READ,
                        reason=control_members.source_read_text(control, answer)[:2000],
                        evidence=json.dumps(facts, sort_keys=True),
                    )
                )
            await db.commit()
    except Exception:
        logger.warning("CTEM case check: the control was not read live at its start", exc_info=True)


async def finish(run: Any) -> None:
    """Record a check whose run ended without a result as failed. Never raises."""
    if checked_case_id(run) is None:
        return
    from app.core.database import async_session

    try:
        async with async_session() as db:
            found = await _checked_case(db, run)
            if found is None:
                return
            case, history = found
            ask = newest_ask(history)
            if ask is None or newest_result(history, clock.as_utc(ask.at)) is not None:
                return
            db.add(case_events.case_event(case.id, SYSTEM_ACTOR, CASE_CHECK, datetime.now(UTC), to_value=FAILED))
            await db.commit()
    except Exception:
        logger.warning("CTEM case check: its end without a result was not recorded", exc_info=True)


async def record_result(
    db: AsyncSession, case: CtemCase, value: Any, *, actor: str, history: list[Any], now: datetime
) -> None:
    """Write what the running check read on *case*; the caller commits.

    *value*: ``{status: read|failed, source, read_at, devices: [{name, open}], summary}``.
    """
    limit = current_limit()
    if limit is None or limit.kind != LIMIT_KIND or limit.subject != str(case.id):
        raise rules.CaseRuleError("check_result is recorded only by a check a person asked for on this case")
    ask = newest_ask(history)
    asked_at = clock.as_utc(ask.at) if ask is not None else None
    if asked_at is None:
        raise rules.CaseRuleError("no check was asked for on this case")
    if not isinstance(value, dict) or value.get("status") not in (READ, FAILED):
        raise rules.CaseRuleError("check_result.status must be read or failed")
    status = value["status"]
    source = _text(value, "source", SOURCE_MAX)
    summary = _text(value, "summary", SUMMARY_MAX)
    read_at = _read_at(value.get("read_at"), asked_at, now)
    facts: dict[str, Any] = {"source": source, "read_at": read_at.isoformat()}
    devices = value.get("devices")
    if status == FAILED:
        if devices:
            raise rules.CaseRuleError("a failed read lists no device: record only why it failed in summary")
    else:
        named = _devices(devices)
        members = await case_devices.case_devices(db, case)
        open_names, known = members.open_hosts()
        if open_names and not named:
            raise rules.CaseRuleError(
                "check_result.devices is empty and the case has open devices: read them at the source, or record "
                "the read as failed"
            )
        not_read = [n for n in open_names if asset_keys.asset_key(n) not in named]
        facts["devices_read"] = len(named)
        facts["devices_open"] = sum(named.values())
        facts["devices_not_read"] = len(not_read)
        facts["devices_known"] = known
        if not_read:
            facts["not_read"] = not_read[:50]
    db.add(
        case_events.case_event(
            case.id, actor, CASE_CHECK, now, to_value=status, reason=summary, evidence=json.dumps(facts, sort_keys=True)
        )
    )


def _text(value: Mapping[str, Any], name: str, limit: int) -> str:
    text = " ".join(str(value.get(name) or "").split())
    if not text:
        raise rules.CaseRuleError(f"check_result.{name} is required")
    if len(text) > limit:
        raise rules.CaseRuleError(f"check_result.{name}: at most {limit} characters")
    return text


def _read_at(value: Any, asked_at: datetime, now: datetime) -> datetime:
    try:
        read_at = clock.as_utc(datetime.fromisoformat(str(value or "").replace("Z", "+00:00")))
    except ValueError:
        read_at = None
    if read_at is None:
        raise rules.CaseRuleError("check_result.read_at must be the ISO-8601 time the source was read")
    if read_at < asked_at.replace(microsecond=0):
        raise rules.CaseRuleError(
            f"check_result.read_at is before the check was asked for ({asked_at.isoformat()}): read the source again"
        )
    if read_at > now + CLOCK_SKEW:
        raise rules.CaseRuleError("check_result.read_at is later than now")
    return read_at


def _devices(value: Any) -> dict[str, bool]:
    """The devices read, by folded name: whether the source still reports each open. Listed twice, open wins."""
    if not isinstance(value, list) or len(value) > DEVICES_MAX:
        raise rules.CaseRuleError(
            f"check_result.devices must list each device read, {{name, open}}, at most {DEVICES_MAX}"
        )
    named: dict[str, bool] = {}
    for item in value:
        key = asset_keys.asset_key(str(item.get("name") or "")) if isinstance(item, dict) else ""
        if not key or not isinstance(item.get("open"), bool):
            raise rules.CaseRuleError("each entry of check_result.devices needs name and open (true or false)")
        named[key] = named.get(key, False) or item["open"]
    return named
