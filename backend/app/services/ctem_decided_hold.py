# SPDX-License-Identifier: Apache-2.0

"""#5961: a fix key a person closed by decision never reopens a case on a signal with nothing new.

A patch case resolved ``closed_by_decision`` records a person's answer about the remediation ("do not
fix: library copies only"), for the devices or subjects its members name. Per-device vulnerability
signals from an active source (Defender) keep arriving after that close with the same facts. The
#5618 hold reads passive sightings only, so before #5961 each such signal opened a new case on the
same key, with a full loop run, and the person was asked again. The rule, read under the key lock by
:func:`app.services.ctem_case_loop.open_from_signal` when no open case holds the key and the #5618
and #5902 holds did not apply:

- :func:`decided_case_for_key`: the newest resolved case of the key, when its resolution is
  ``closed_by_decision`` (a newer case resolved another way leaves the key undecided);
- :func:`decided_members`: what the decided case's members carried: their subjects, devices, facts and fixed versions;
- :func:`unweighed_fact`: whether the signal brings a fact the decision did not weigh: one
  :func:`app.services.ctem_settled_relevance.new_relevance_fact` counts (KEV, PIR, proof of exploitation, a CVSS or
  EPSS rise), or a fixed version none of the members recorded (pure);
- :func:`read_decided`: what the decision covers. About a flaw or its fix, the devices the case held (#6703): the
  devices of every close by decision of the key, back to the last case resolved another way, and of every valid
  acceptance of the flaw add up, and a signal that names a device none of them held opens a case. About any other
  subject (a threat, a blind spot on a device), that subject (:func:`new_decision_fact`);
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

if TYPE_CHECKING:
    from app.services.ctem_decision_devices import Decision, Reading

logger = logging.getLogger(__name__)

#: The resolution of a case a person closed by decision (``ctem_resolved_sighting.HOLDING_RESOLUTIONS``).
CLOSED_BY_DECISION = "closed_by_decision"
#: The note the decided case's history gets for each held signal.
SIGHTING_NOTE = "signal on what this case closed by decision, no new fact: case kept resolved (#5961)"


def _plain(value: Any) -> str:
    return str(value or "").strip().lower()


def subject_of(kind: Any, ref: Any) -> tuple[str, str]:
    """The comparable ``(kind, ref)`` of a signal subject, ref normalized (pure)."""
    from app.services import ctem_case_loop as loop

    return _plain(kind), loop._norm(str(ref or ""))


def fixed_version_of(evidence: Any) -> str:
    """The fixed version a signal's *evidence* names, lower case, ``""`` when none (pure).

    Read from the evidence on both sides (the signal and the decided case's members), so one source
    of the version is compared with itself.
    """
    return _plain(evidence.get("fixed_version")) if isinstance(evidence, dict) else ""


def new_decision_fact(signal: Any, members: dict[str, Any], *, weigh_fixed_version: bool = True) -> str:
    """What *signal* brings that the decision did not weigh, ``""`` when nothing; pure.

    *members* is :func:`decided_members` of the decided case. The rule of a decision about a subject; for one about a
    flaw the devices take the place of the subject (:func:`app.services.ctem_decision_devices.coverage`).
    """
    subject = subject_of(getattr(signal, "subject_kind", None), getattr(signal, "subject_ref", None))
    if not subject[1] or subject not in members.get("subjects", set()):
        return "not a member of the decided case"
    return unweighed_fact(signal, members, weigh_fixed_version=weigh_fixed_version)


def unweighed_fact(signal: Any, members: Mapping[str, Any], *, weigh_fixed_version: bool = True) -> str:
    """The relevance fact or fixed version of *signal* no member carried, ``""`` when none; pure.

    *weigh_fixed_version* off (#6407, a risk accepted with the fix known) leaves the fixed version out.
    """
    from app.services.ctem_settled_relevance import new_relevance_fact

    why = new_relevance_fact(signal, members.get("facts") or {})
    if why:
        return why
    version = fixed_version_of(getattr(signal, "evidence", None)) if weigh_fixed_version else ""
    if version and version not in members.get("fixed_versions", set()):
        return f"fixed version {version}, none recorded on the decided case"
    return ""


async def decided_case_for_key(
    db: AsyncSession, organization_id: uuid.UUID, vertical: str, keys: tuple[str, ...]
) -> Any:
    """The newest resolved, non-demo case holding one of *keys*, when a person closed it by decision."""
    from app.models.ctem_case import CtemCase
    from app.services.ctem_case_loop import join_keys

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
        if any(k in wanted for k in join_keys(case)):
            return case if case.resolution_kind == CLOSED_BY_DECISION else None
    return None


async def decided_members(db: AsyncSession, case: Any) -> dict[str, Any]:
    """What the members of *case* carried: ``{members, subjects, facts, fixed_versions}``, the last three added up."""
    from app.services.ctem_decision_devices import case_members

    members = (await case_members(db, [case])).get(case.id, [])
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


async def read_decided(
    db: AsyncSession, signal: Any, *, vertical: str, keys: tuple[str, ...], now: datetime
) -> Reading:
    """Whether what a person decided on *keys* holds *signal*; writes nothing.

    Every close by decision of the key counts, back to the last case resolved another way, and so does every valid
    acceptance of the flaw: the devices of all of them add up (#6703). A decision that did not weigh a fact the
    signal brings covers nothing. The devices are compared last, only when nothing else sends the signal on.
    """
    from app.services import ctem_accepted_device as acceptances
    from app.services import ctem_accepted_risks as ledger
    from app.services import ctem_case_loop as loop
    from app.services.ctem_decision_devices import Decision, Reading, compares_devices, coverage
    from app.services.ctem_settled_relevance import closes_for_key

    case = await decided_case_for_key(db, signal.organization_id, vertical, keys)
    if case is None:
        return Reading()
    if not compares_devices(signal, keys[0]):
        members = await decided_members(db, case)
        why = new_decision_fact(signal, members)
        if why:
            logger.info("CTEM #5961: signal %s opens past decided case %s (%s)", signal.id, case.id, why)
            return Reading()
        return Reading(held=(Decision(case, members),))
    closes = await closes_for_key(db, signal.organization_id, vertical, keys, kind=CLOSED_BY_DECISION)
    decisions: list[Decision] = []
    for close in [case, *(c for c in closes if c.id != case.id)]:
        members = await decided_members(db, close)
        why = unweighed_fact(signal, members)
        if why:
            logger.info(
                "CTEM #5961: signal %s brings a fact decided case %s did not weigh (%s)", signal.id, close.id, why
            )
            continue
        decisions.append(Decision(close, members))
    if not decisions:
        return Reading()
    fix = loop.fix_of(signal)
    accepted = await ledger.decisions_on(db, signal, vertical=vertical, now=now)
    return await coverage(db, signal, [*decisions, *accepted], acceptances.signal_sides(signal, fix)[1])


def write_decided(signal: Any, reading: Reading, now: datetime) -> None:
    """Put *signal* on the watchlist with the reason *reading* gives."""
    from app.models.ctem_signal import HOLD_RULE_KEY
    from app.services import ctem_case_loop as loop
    from app.services.ctem_settled_relevance import HOLD_RULE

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
        "reason": f"{where}{', the same devices' if reading.compared else ''}, no new fact"[: loop.COLUMN_MAX],
        "reason_code": loop.DECIDED_SAME_DEVICES_CODE if reading.compared else loop.DECIDED_NO_NEW_FACT_CODE,
        "reason_params": {
            "case_id": str(case.id),
            "resolved": closed.date().isoformat() if isinstance(closed, datetime) else "",
            **fact_params(reading),
        },
        HOLD_RULE_KEY: HOLD_RULE,
    }
    signal.updated_at = now


def case_names(decisions: Iterable[Decision]) -> str:
    """The case ids of *decisions*, as a reason names them (pure)."""
    return ", ".join(dict.fromkeys(str(d.case.id) for d in decisions if d.case.id is not None))


def fact_params(reading: Reading) -> dict[str, Any]:
    """The parameters of the next step sentence: the score steps, and whether the flaw was decided known exploited.

    Known exploited only when every decision that holds the signal weighed it: else that fact still opens a case.
    """
    from app.services.ctem_settled_relevance import CVSS_STEP, EPSS_STEP

    params: dict[str, Any] = {"cvss_step": CVSS_STEP, "epss_step": EPSS_STEP}
    if all((d.members.get("facts") or {}).get("kev") for d in reading.held):
        params["known_exploited"] = 1
    return params


async def hold_on_decided(db: AsyncSession, signal: Any, *, vertical: str, keys: tuple[str, ...], now: datetime) -> Any:
    """Keep a signal with no new fact on the devices decided off a new case; the case, else ``None``.

    Each case that covers one of its devices records the signal. When the devices could not be compared the case is
    answered and the signal left confirmed with no case, so the next sweep decides it. The caller holds the key lock
    and commits.
    """
    from app.services import ctem_accepted_device as acceptances

    reading = await read_decided(db, signal, vertical=vertical, keys=keys, now=now)
    if not reading.held:
        if reading.new_device:
            logger.info("CTEM #6703: signal %s names a device no decision on its key covers", signal.id)
        return None
    if reading.unread:
        logger.info("CTEM #6703: signal %s waits, its devices not compared", signal.id)
        return reading.held[0].case
    write_decided(signal, reading, now)
    for held in reading.held:
        if held.case.id is None:
            continue  # An accepted risk of no case.
        note = acceptances.SIGHTING_NOTE if held.accepted else SIGHTING_NOTE
        db.add(sighting_event(held.case, signal, note, now, accepted=held.accepted))
    return reading.held[0].case


def sighting_event(case: Any, signal: Any, note: str, now: datetime, *, accepted: bool) -> Any:
    """The history entry of a held signal on the case that holds it: no state change, no member added.

    *accepted*: the case is accepted as a risk, else a person closed it (#6714: the History says which).
    """
    from app.services import ctem_case_loop as loop
    from app.services.ctem.core.system_actor import SYSTEM_ACTOR
    from app.services.ctem.signals.case_link import SIGNAL_HELD_ACCEPTED, SIGNAL_HELD_CLOSED, SIGNAL_SOURCE

    issue = f"{SIGNAL_SOURCE}:{signal.id}"
    held = SIGNAL_HELD_ACCEPTED if accepted else SIGNAL_HELD_CLOSED
    return loop._event(case.id, SYSTEM_ACTOR, "signal", now, issue=issue, to_value=held, reason=note)


__all__ = [
    "CLOSED_BY_DECISION",
    "SIGHTING_NOTE",
    "case_names",
    "decided_case_for_key",
    "decided_members",
    "fact_params",
    "fixed_version_of",
    "hold_on_decided",
    "new_decision_fact",
    "read_decided",
    "sighting_event",
    "subject_of",
    "unweighed_fact",
    "write_decided",
]
