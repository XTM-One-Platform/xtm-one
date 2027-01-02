# SPDX-License-Identifier: Apache-2.0

"""#5961: a fix key a person closed by decision never reopens a case on a signal with nothing new.

A patch case resolved ``closed_by_decision`` records a person's answer about the remediation ("do not
fix: library copies only"), for the devices or subjects its members name. Per-device vulnerability
signals from an active source (Defender) keep arriving after that close with the same facts. The
#5618 hold reads passive sightings only, so before #5961 each such signal opened a new case on the
same key, with a full loop run, and the person was asked again. The rule, read under the key lock by
:func:`app.services.ctem.cases.case_open.open_from_signal` when no open case holds the key and the #5618
and #5902 holds did not apply:

- :func:`decided_case_for_key`: the newest resolved case of the key, when its resolution is
  ``closed_by_decision`` (a newer case resolved another way leaves the key undecided);
- :func:`decided_members`: what the decided case's members carried: their subjects, devices, facts and fixed versions;
- :func:`unweighed_fact`: whether the signal brings a fact the decision did not weigh: one
  :func:`app.services.ctem.risks.new_facts.new_relevance_fact` counts (KEV, PIR, proof of exploitation, a CVSS or
  EPSS rise), or a fixed version none of the members recorded (pure);
- :func:`read_decided`: what the decision covers. About a flaw or its fix, the devices the case held (#6703): the
  devices of every close by decision of the key, back to the last case resolved another way, and of every valid
  acceptance of the flaw add up, and a signal that names a device none of them held opens a case. About any other
  subject (a threat, a blind spot on a device), that subject (:func:`new_decision_fact`). A code finding that names an
  advisory is held by the closes that covered that advisory in its repository, whatever the branch (#7583);
- :func:`hold_on_decided`: nothing new, so no case and no gate: the signal goes to the watchlist with the reason code
  ``decided_same_devices``, or ``decided_no_new_fact`` when no device was compared, and each case that covers one of
  its devices records it in its history (a ``signal`` event, no state change, no member added). Active or passive
  does not matter: the decision is about the remediation, not about exposure. A later signal is decided again.

The caller commits.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Iterable, Mapping
from datetime import datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import String, cast, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.ctem.risks import accepted_device as acceptances
from app.services.ctem.risks import accepted_risks as ledger
from app.services.ctem.risks import case_events, decision_subject, new_facts
from app.services.ctem.scoping import (
    accepted_sightings,
    admission,
    decision_devices,
    fix_resolution,
    flaw_closes,
    join_keys,
    settled_relevance,
    sighting_events,
)
from app.services.ctem.scoping.flaw_closes import CLOSED_BY_DECISION

if TYPE_CHECKING:
    from app.services.ctem.risks.decision_subject import Decision
    from app.services.ctem.scoping.decision_devices import Reading

logger = logging.getLogger(__name__)

#: The note the decided case's history gets for each held signal.
SIGHTING_NOTE = "signal on what this case closed by decision, no new fact: case kept resolved (#5961)"


def new_decision_fact(signal: Any, members: dict[str, Any], *, weigh_fixed_version: bool = True) -> str:
    """What *signal* brings that the decision did not weigh, ``""`` when nothing; pure.

    *members* is :func:`decided_members` of the decided case. The rule of a decision about a subject; for one about a
    flaw the devices take the place of the subject (:func:`app.services.ctem.scoping.decision_devices.coverage`).
    """
    subject = decision_subject.subject_of(getattr(signal, "subject_kind", None), getattr(signal, "subject_ref", None))
    if not subject[1] or subject not in members.get("subjects", set()):
        return "not a member of the decided case"
    return unweighed_fact(signal, members, weigh_fixed_version=weigh_fixed_version)


def unweighed_fact(signal: Any, members: Mapping[str, Any], *, weigh_fixed_version: bool = True) -> str:
    """The relevance fact or fixed version of *signal* no member carried, ``""`` when none; pure.

    *weigh_fixed_version* off (#6407, a risk accepted with the fix known) leaves the fixed version out.
    """
    why = new_facts.new_relevance_fact(signal, members.get("facts") or {})
    if why:
        return why
    version = decision_subject.fixed_version_of(getattr(signal, "evidence", None)) if weigh_fixed_version else ""
    if version and version not in members.get("fixed_versions", set()):
        return f"fixed version {version}, none recorded on the decided case"
    return ""


async def decided_case_for_key(
    db: AsyncSession, organization_id: uuid.UUID, vertical: str, keys: tuple[str, ...]
) -> Any:
    """The newest resolved, non-demo case holding one of *keys*, when a person closed it by decision."""
    from app.models.ctem_case import CtemCase

    wanted = [k for k in dict.fromkeys(keys) if k]
    if not wanted:
        return None
    rows = (
        await db.execute(
            select(CtemCase)
            .where(
                CtemCase.organization_id == organization_id,
                CtemCase.vertical == vertical,
                CtemCase.state == "resolved",
                CtemCase.demo.is_(False),
                or_(*(cast(CtemCase.keys, String).contains(f'"{k}"') for k in wanted)),
            )
            .order_by(CtemCase.state_since.desc())
            .limit(5)
        )
    ).scalars()
    for case in rows:
        if any(k in wanted for k in join_keys.join_keys(case)):
            return case if case.resolution_kind == CLOSED_BY_DECISION else None
    return None


async def decided_members(db: AsyncSession, case: Any) -> dict[str, Any]:
    """What the members of *case* carried: ``{members, subjects, facts, fixed_versions}``, the last three added up."""
    members = (await decision_devices.case_members(db, [case])).get(case.id, [])
    known: dict[str, Any] = {"kev": False, "pir": False, "cvss": None, "epss": None}
    for member in members:
        known["kev"] = known["kev"] or member.facts["kev"]
        known["pir"] = known["pir"] or member.facts["pir"]
        for name in ("cvss", "epss"):
            value = member.facts[name]
            if value is not None and (known[name] is None or value > known[name]):
                known[name] = value
    return {
        "members": members,
        "subjects": {m.about for m in members if m.about[1]},
        "facts": known,
        "fixed_versions": {m.fixed_version for m in members if m.fixed_version},
    }


async def _read_flaw(db: AsyncSession, signal: Any, about: flaw_closes.FlawReading) -> Reading:
    """Whether the closes by decision of *about*, which covered the advisory of *signal*, hold it where it was found."""
    if about.kind != CLOSED_BY_DECISION:
        return decision_devices.Reading(why=about.why)
    weighed: list[flaw_closes.FlawClose] = []
    members: dict[uuid.UUID, dict[str, Any]] = {}
    for close in about.closes:
        carried = await decided_members(db, close.case)
        if why := unweighed_fact(signal, carried):
            logger.info("CTEM #5961: signal %s opens past decided case %s (%s)", signal.id, close.case.id, why)
            continue
        weighed.append(close)
        members[close.case.id] = carried
    if not weighed:
        return decision_devices.Reading()
    place = await flaw_closes.where_covered(db, signal, weighed)
    held = tuple(decision_subject.Decision(close.case, members[close.case.id]) for close in place.held)
    return decision_devices.Reading(held=held, unread=place.unread, new_device=bool(place.why), why=place.why)


async def read_decided(
    db: AsyncSession, signal: Any, *, vertical: str, keys: tuple[str, ...], now: datetime
) -> Reading:
    """Whether what a person decided on *keys* holds *signal*; writes nothing.

    Every close by decision of the key counts, back to the last case resolved another way, and so does every valid
    acceptance of the flaw: the devices of all of them add up (#6703). A decision that did not weigh a fact the
    signal brings covers nothing. The devices are compared last, only when nothing else sends the signal on.
    """
    about = await flaw_closes.closes_about(db, signal, vertical=vertical, keys=keys)
    if about is not None:
        return await _read_flaw(db, signal, about)
    case = await decided_case_for_key(db, signal.organization_id, vertical, keys)
    if case is None:
        return decision_devices.Reading()
    if not decision_devices.compares_devices(signal, keys[0]):
        members = await decided_members(db, case)
        why = new_decision_fact(signal, members)
        if why:
            logger.info("CTEM #5961: signal %s opens past decided case %s (%s)", signal.id, case.id, why)
            return decision_devices.Reading()
        return decision_devices.Reading(held=(decision_subject.Decision(case, members),))
    closes = await settled_relevance.closes_for_key(db, signal.organization_id, vertical, keys, kind=CLOSED_BY_DECISION)
    decisions: list[decision_subject.Decision] = []
    for close in [case, *(c for c in closes if c.id != case.id)]:
        members = await decided_members(db, close)
        why = unweighed_fact(signal, members)
        if why:
            logger.info(
                "CTEM #5961: signal %s brings a fact decided case %s did not weigh (%s)", signal.id, close.id, why
            )
            continue
        decisions.append(decision_subject.Decision(close, members))
    if not decisions:
        return decision_devices.Reading()
    fix = fix_resolution.fix_of(signal)
    accepted = await ledger.decisions_on(db, signal, vertical=vertical, now=now)
    return await decision_devices.coverage(
        db, signal, [*decisions, *accepted], accepted_sightings.signal_sides(signal, fix)[1]
    )


def write_decided(signal: Any, reading: Reading, now: datetime) -> None:
    """Put *signal* on the watchlist with the reason *reading* gives."""
    from app.models.ctem_signal import HOLD_RULE_KEY

    case = reading.held[0].case
    closed = getattr(case, "state_since", None)
    decision = signal.decision if isinstance(signal.decision, dict) else {}
    where = f"closed by decision on resolved case {case_names(d for d in reading.held if not d.accepted)}"
    accepted = case_names(d for d in reading.held if d.accepted)
    where += f", accepted as a risk on case {accepted}" if accepted else ""
    signal.state = "watchlist"
    signal.decision = {
        **decision,
        "outcome": "watchlist",
        "state": "watchlist",
        "reason": f"{where}{', the same devices' if reading.compared else ''}, no new fact"[: case_events.COLUMN_MAX],
        "reason_code": admission.DECIDED_SAME_DEVICES_CODE if reading.compared else admission.DECIDED_NO_NEW_FACT_CODE,
        "reason_params": {
            "case_id": str(case.id),
            "resolved": closed.date().isoformat() if isinstance(closed, datetime) else "",
            **fact_params(reading),
        },
        HOLD_RULE_KEY: new_facts.hold_rule(signal),
    }
    signal.updated_at = now


def case_names(decisions: Iterable[Decision]) -> str:
    """The case ids of *decisions*, as a reason names them (pure)."""
    return ", ".join(dict.fromkeys(str(d.case.id) for d in decisions if d.case.id is not None))


def fact_params(reading: Reading) -> dict[str, Any]:
    """The parameters of the next step sentence: the score steps, and whether the flaw was decided known exploited.

    Known exploited only when every decision that holds the signal weighed it: else that fact still opens a case.
    """
    params: dict[str, Any] = {"cvss_step": new_facts.CVSS_STEP, "epss_step": new_facts.EPSS_STEP}
    if all((d.members.get("facts") or {}).get("kev") for d in reading.held):
        params["known_exploited"] = 1
    return params


async def hold_on_decided(
    db: AsyncSession,
    signal: Any,
    *,
    vertical: str,
    keys: tuple[str, ...],
    now: datetime,
    notes: list[str] | None = None,
) -> Any:
    """Keep a signal with no new fact on the devices decided off a new case; the case, else ``None``.

    Each case that covers one of its devices records the signal. When the devices could not be compared the case is
    answered and the signal left confirmed with no case, so the next sweep decides it. The caller holds the key lock
    and commits. *notes* gets what the case that opens is told of the closed one (#7583).
    """
    reading = await read_decided(db, signal, vertical=vertical, keys=keys, now=now)
    if not reading.held:
        if reading.new_device:
            logger.info("CTEM #6703: signal %s names a device no decision on its key covers", signal.id)
        if notes is not None and reading.why:
            notes.append(reading.why)
        return None
    if reading.unread:
        logger.info("CTEM #6703: signal %s waits, its devices not compared", signal.id)
        return reading.held[0].case
    write_decided(signal, reading, now)
    for held in reading.held:
        if held.case.id is None:
            continue  # An accepted risk of no case.
        note = acceptances.SIGHTING_NOTE if held.accepted else SIGHTING_NOTE
        db.add(sighting_events.sighting_event(held.case, signal, note, now, accepted=held.accepted))
    return reading.held[0].case


__all__ = [
    "CLOSED_BY_DECISION",
    "SIGHTING_NOTE",
    "case_names",
    "decided_case_for_key",
    "decided_members",
    "fact_params",
    "hold_on_decided",
    "new_decision_fact",
    "read_decided",
    "unweighed_fact",
    "write_decided",
]
