# SPDX-License-Identifier: Apache-2.0

"""#6703: a person's decision on a case covers the devices the case held, not the flaw everywhere.

The subject of a CVE signal is the CVE, so comparing subjects made every device a member of the case accepted as a
risk, or closed by decision, on that CVE. Read by the #5971 hold (:mod:`app.services.ctem_accepted_device`) and the
#5961 hold (:mod:`app.services.ctem_decided_hold`):

- :func:`compares_devices`: whether the decision is about a flaw or its fix, whose devices are compared. For any other
  subject (a threat, a blind spot on a device) the subject itself is what the person decided;
- :func:`case_members`: what the signals of a closed case carried: subject, CVEs, devices, facts, fixed version;
- :func:`note_covered`: a signal that leaves its closed case (#6416), or whose devices a sighting changes, is recorded
  on the case as it was at the decision (a ``covered_devices`` event, served to no reader), and :func:`case_members`
  reads that record. A flaw re-seen on a device the case did not hold gets a signal of its own instead
  (:mod:`app.services.ctem_member_devices`, #6728). A close whose signals changed before this rule covers what they
  name now;
- :func:`coverage`: which cases cover the devices of a signal, the devices of all of them added up. One decision per
  case and several cases per CVE is the normal shape.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.ctem_settled_devices import Devices, devices_covered, named_devices

#: The case event holding what a signal said when its case closed: ``issue`` the signal, ``evidence`` the record.
COVERED_KIND = "covered_devices"
#: Its ``to_value`` once no device of the signal is left to compare (#6728); empty while a comparison is owed.
COMPARED = "compared"


@dataclass(frozen=True)
class Member:
    """What one signal of a closed case carried."""

    about: tuple[str, str]
    cves: frozenset[str]
    devices: Devices
    facts: Mapping[str, Any]
    fixed_version: str = ""


@dataclass(frozen=True)
class Decision:
    """One case a person decided, with its members (``ctem_decided_hold.decided_members``)."""

    case: Any
    members: Mapping[str, Any]
    accepted: bool = False


@dataclass(frozen=True)
class Reading:
    """What a decision hold read: the decisions that hold the signal, none when it goes on to a case.

    *compared*: held on its devices, not on its subject. *device*: held by the acceptance of its own device (#5935).
    *new_device*: only a device no decision covers sends it on. *unread*: the devices could not be compared, so
    nothing is decided.
    """

    held: tuple[Decision, ...] = ()
    compared: bool = False
    device: str = ""
    new_device: bool = False
    unread: bool = False


def compares_devices(signal: Any, key: str) -> bool:
    """Whether a decision on *signal*, whose fix key is *key*, is about a flaw or a fix on devices (pure).

    Coverage or a control to restore is about its subject, whatever the subject is.
    """
    from app.services import ctem_case_loop as loop

    if key.startswith(("restore_coverage:", "restore_control:")):
        return False
    kind = str(getattr(signal, "subject_kind", None) or "")
    if kind == "asset":
        return key.startswith(loop.FIX_KEY_PREFIX) or (key.startswith("patch:") and bool(loop.signal_cves(signal)))
    return kind in ("vulnerability", "software")


def member_of(row: Any) -> Member:
    """The :class:`Member` a signal, or a row of its columns, is (pure)."""
    from app.services import ctem_case_loop as loop
    from app.services.ctem_decided_hold import fixed_version_of, subject_of
    from app.services.ctem_settled_relevance import signal_facts

    return Member(
        about=subject_of(row.subject_kind, row.subject_ref),
        cves=frozenset(loop.signal_cves(row)),
        devices=named_devices(row.subject_kind, row.subject_ref, row.evidence, row.decision),
        # #6885: with who gave each score, so another source's figure is not read as a rise.
        facts=signal_facts(row.evidence, row.decision, row.trigger_path, getattr(row, "source_provider", "")),
        fixed_version=fixed_version_of(row.evidence),
    )


def covered_record(member: Member) -> str:
    """*member* as the ``covered_devices`` event stores it (pure)."""
    devices = member.devices
    return json.dumps(
        {
            "about": list(member.about),
            "cves": sorted(member.cves),
            "names": list(devices.names),
            "addresses": list(devices.addresses),
            "ids": list(devices.ids),
            "one": devices.one,
            "facts": dict(member.facts),
            "fixed_version": member.fixed_version,
        }
    )


def recorded_member(record: Any) -> Member | None:
    """The :class:`Member` a ``covered_devices`` event holds, ``None`` when it cannot be read (pure)."""
    try:
        held = json.loads(record or "")
        kind, ref = held["about"]
        devices = Devices(tuple(held["names"]), tuple(held["addresses"]), tuple(held["ids"]), one=held["one"] is True)
        return Member((kind, ref), frozenset(held["cves"]), devices, dict(held["facts"]), held["fixed_version"])
    except (KeyError, TypeError, ValueError):
        return None


async def _records(db: AsyncSession, cases: Sequence[Any]) -> dict[uuid.UUID, dict[str, Member]]:
    """Per case, the members recorded since it closed, by the signal they were (``signal:<id>``)."""
    from app.models.ctem_case import CtemCaseEvent
    from app.services import ctem_cases as rules

    closed = {case.id: rules.as_utc(getattr(case, "state_since", None)) for case in cases}
    rows = (
        await db.execute(
            select(CtemCaseEvent.case_id, CtemCaseEvent.issue, CtemCaseEvent.at, CtemCaseEvent.evidence)
            .where(CtemCaseEvent.case_id.in_(list(closed)), CtemCaseEvent.kind == COVERED_KIND)
            .order_by(CtemCaseEvent.at.asc())
        )
    ).all()
    out: dict[uuid.UUID, dict[str, Member]] = {}
    for case_id, issue, at, evidence in rows:
        since = closed.get(case_id)
        member = recorded_member(evidence)
        if member is None or (since is not None and (rules.as_utc(at) or since) < since):
            continue  # Written on an earlier close: the case was reopened since.
        out.setdefault(case_id, {}).setdefault(str(issue or ""), member)
    return out


async def recorded_members(db: AsyncSession, case: Any) -> dict[str, Member]:
    """The members of *case* recorded since it closed, by the signal they were (``signal:<id>``)."""
    return (await _records(db, [case])).get(case.id, {})


async def case_members(db: AsyncSession, cases: Sequence[Any]) -> dict[uuid.UUID, list[Member]]:
    """Per case of *cases* (closed), what its signals carried at the close: two statements."""
    from app.models.ctem_signal import CtemSignal

    if not cases:
        return {}
    rows = (
        await db.execute(
            select(
                CtemSignal.id,
                CtemSignal.case_id,
                CtemSignal.subject_kind,
                CtemSignal.subject_ref,
                CtemSignal.subject_label,
                CtemSignal.evidence,
                CtemSignal.decision,
                CtemSignal.trigger_path,
                CtemSignal.source_provider,
            ).where(CtemSignal.case_id.in_([case.id for case in cases]))
        )
    ).all()
    recorded = await _records(db, cases)
    out: dict[uuid.UUID, list[Member]] = {case.id: list(recorded.get(case.id, {}).values()) for case in cases}
    for row in rows:
        if f"signal:{row.id}" not in recorded.get(row.case_id, {}):
            out[row.case_id].append(member_of(row))
    return out


async def note_covered(db: AsyncSession, row: Any, before: Any, *, at: datetime, leaves: bool = False) -> None:
    """Record on the closed case of *row* what the signal said before a sighting changed the devices it names.

    *before* is its evidence at that time; *leaves*: the signal is about to leave the case. Once per signal and
    close. Reads nothing when neither applies. The caller commits.
    """
    from types import SimpleNamespace

    from app.models.ctem_case import OPEN_STATES, CtemCase, CtemCaseEvent
    from app.services.ctem.core.system_actor import SYSTEM_ACTOR

    kind, ref = row.subject_kind, row.subject_ref
    held = named_devices(kind, ref, before, row.decision)
    if row.case_id is None:
        return
    if not leaves and set(held.names) == set(named_devices(kind, ref, row.evidence, row.decision).names):
        return
    case = await db.get(CtemCase, row.case_id)
    if case is None or case.state in OPEN_STATES:
        return
    issue = f"signal:{row.id}"
    if issue in (await _records(db, [case])).get(case.id, {}):
        return
    said = SimpleNamespace(
        subject_kind=kind,
        subject_ref=ref,
        subject_label=row.subject_label,
        evidence=before,
        decision=row.decision,
        trigger_path=row.trigger_path,
        source_provider=row.source_provider,
    )
    db.add(
        CtemCaseEvent(
            case_id=case.id,
            actor=SYSTEM_ACTOR,
            kind=COVERED_KIND,
            at=at,
            issue=issue,
            to_value=COMPARED if leaves else None,
            evidence=covered_record(member_of(said)),
        )
    )


def members_about(signal: Any, decision: Decision, fixes: Iterable[str]) -> list[Member]:
    """The members of *decision* that answer for *signal*: the same subject, one of its CVEs, or its fix (pure)."""
    from app.services import ctem_case_loop as loop
    from app.services.ctem_decided_hold import subject_of

    members: Sequence[Member] = decision.members.get("members") or ()
    if set(fixes).intersection(k for k in getattr(decision.case, "keys", None) or [] if isinstance(k, str)):
        return list(members)
    subject = subject_of(getattr(signal, "subject_kind", None), getattr(signal, "subject_ref", None))
    cves = set(loop.signal_cves(signal))
    return [m for m in members if (m.about == subject and subject[1]) or cves & m.cves]


async def coverage(db: AsyncSession, signal: Any, decisions: Sequence[Decision], fixes: Iterable[str]) -> Reading:
    """Which of *decisions* hold the devices of *signal*, added up; *fixes* are the fix keys the signal names.

    The decisions held are those that cover a device, the first of them for each device. A signal that names no
    device is held only by a member about the same subject that named none either.
    """
    from app.services.ctem_decided_hold import subject_of

    fixes = tuple(fixes)
    about = [(d, members_about(signal, d, fixes)) for d in decisions]
    about = [(d, members) for d, members in about if members]
    if not about:
        return Reading()
    devices = named_devices(signal.subject_kind, signal.subject_ref, signal.evidence, signal.decision)
    if not devices.names:
        subject = subject_of(signal.subject_kind, signal.subject_ref)
        for decision, members in about:
            if any(m.about == subject and not m.devices.names for m in members):
                return Reading(held=(decision,))
        return Reading(new_device=True)
    groups = [[m.devices for m in members] for _, members in about]
    covered = await devices_covered(db, signal.organization_id, devices, groups)
    if covered is None:
        return Reading(held=(about[0][0],), compared=True, unread=True)
    if not all(covered.values()):
        return Reading(new_device=True)
    held = dict.fromkeys(i for covering in covered.values() for i in covering)
    return Reading(held=tuple(about[i][0] for i in held), compared=True)


__all__ = [
    "COMPARED",
    "COVERED_KIND",
    "Decision",
    "Member",
    "Reading",
    "case_members",
    "compares_devices",
    "coverage",
    "covered_record",
    "member_of",
    "members_about",
    "note_covered",
    "recorded_member",
    "recorded_members",
]
