# SPDX-License-Identifier: Apache-2.0

"""#6703: a person's decision on a case covers the devices the case held, not the flaw everywhere.

The subject of a CVE signal is the CVE, so comparing subjects made every device a member of the case accepted as a
risk, or closed by decision, on that CVE. Read by the #5971 hold (:mod:`app.services.ctem.risks.accepted_device`) and the
#5961 hold (:mod:`app.services.ctem.scoping.decided_hold`):

- :func:`compares_devices`: whether the decision is about a flaw or its fix, whose devices are compared. For any other
  subject (a threat, a blind spot on a device) the subject itself is what the person decided;
- :func:`case_members`: what the signals of a closed case carried: subject, CVEs, devices, facts, fixed version;
- :func:`note_covered`: a signal that leaves its closed case (#6416), or whose devices a sighting changes, is recorded
  on the case as it was at the decision (a ``covered_devices`` event, served to no reader), and :func:`case_members`
  reads that record. A flaw re-seen on a device the case did not hold gets a signal of its own instead
  (:mod:`app.services.ctem.signals.member_devices`, #6728). A close whose signals changed before this rule covers what they
  name now;
- :func:`coverage`: which cases cover the devices of a signal, the devices of all of them added up. One decision per
  case and several cases per CVE is the normal shape.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any

from sqlalchemy import String, cast, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.ctem.assets.settled_devices import devices_covered, named_devices, stored_devices
from app.services.ctem.core import clock, system_actor
from app.services.ctem.risks import advisory_names, case_keys, decision_subject
from app.services.ctem.scoping import fix_resolution
from app.services.ctem.signals.case_link import COVERED_KIND

#: Its ``to_value`` once no device of the signal is left to compare (#6728); empty while a comparison is owed.
COMPARED = "compared"


@dataclass(frozen=True)
class Reading:
    """What a decision hold read: the decisions that hold the signal, none when it goes on to a case.

    *compared*: held on its devices, not on its subject. *device*: held by the acceptance of its own device (#5935).
    *new_device*: only a device no decision covers sends it on. *why*: what the closed case did not cover, in words for
    the case that opens (#7583). *unread*: the devices could not be compared, so
    nothing is decided.
    """

    held: tuple[decision_subject.Decision, ...] = ()
    compared: bool = False
    device: str = ""
    new_device: bool = False
    unread: bool = False
    why: str = ""


def compares_devices(signal: Any, key: str) -> bool:
    """Whether a decision on *signal*, whose fix key is *key*, is about a flaw or a fix on devices (pure).

    Coverage or a control to restore is about its subject, whatever the subject is.
    """
    if key.startswith(("restore_coverage:", "restore_control:")):
        return False
    kind = str(getattr(signal, "subject_kind", None) or "")
    if kind == "asset":
        return key.startswith(fix_resolution.FIX_KEY_PREFIX) or (
            key.startswith("patch:") and bool(case_keys.signal_cves(signal))
        )
    return kind in ("vulnerability", "software")


def covered_record(member: decision_subject.Member) -> str:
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
            "advisories": sorted(member.advisories),
        }
    )


def recorded_member(record: Any) -> decision_subject.Member | None:
    """The :class:`~app.services.ctem.risks.decision_subject.Member` a ``covered_devices`` event holds, ``None`` when it cannot be read (pure)."""
    try:
        held = json.loads(record or "")
        kind, ref = held["about"]
        devices = stored_devices(held["names"], held["addresses"], held["ids"], one=held["one"] is True)
        return decision_subject.Member(
            (kind, ref),
            frozenset(held["cves"]),
            devices,
            dict(held["facts"]),
            held["fixed_version"],
            # One written before #7583 names its CVEs alone.
            frozenset(held.get("advisories") or held["cves"]),
        )
    except (KeyError, TypeError, ValueError):
        return None


async def _with_advisories(
    db: AsyncSession, recorded: dict[uuid.UUID, dict[str, decision_subject.Member]]
) -> dict[uuid.UUID, dict[str, decision_subject.Member]]:
    """*recorded*, the code findings recorded before #7583 with the advisories their signals name."""
    from app.models.ctem_signal import CtemSignal

    owed = [
        m.signal
        for members in recorded.values()
        for m in members.values()
        if m.about[0] == advisory_names.CODE_KIND and not m.advisories
    ]
    if not owed:
        return recorded
    columns = (CtemSignal.id, CtemSignal.evidence, CtemSignal.subject_ref, CtemSignal.subject_label)
    rows = (await db.execute(select(*columns).where(cast(CtemSignal.id, String).in_(owed)))).all()
    named = {str(row.id): advisory_names.flaw_ids(row) for row in rows}
    return {
        case_id: {
            ref: replace(m, advisories=m.advisories or named.get(m.signal, frozenset())) for ref, m in members.items()
        }
        for case_id, members in recorded.items()
    }


async def _records(db: AsyncSession, cases: Sequence[Any]) -> dict[uuid.UUID, dict[str, decision_subject.Member]]:
    """Per case, the members recorded since it closed, by the signal they were (``signal:<id>``)."""
    from app.models.ctem_case import CtemCaseEvent

    closed = {case.id: clock.as_utc(getattr(case, "state_since", None)) for case in cases}
    rows = (
        await db.execute(
            select(CtemCaseEvent.case_id, CtemCaseEvent.issue, CtemCaseEvent.at, CtemCaseEvent.evidence)
            .where(CtemCaseEvent.case_id.in_(list(closed)), CtemCaseEvent.kind == COVERED_KIND)
            .order_by(CtemCaseEvent.at.asc())
        )
    ).all()
    out: dict[uuid.UUID, dict[str, decision_subject.Member]] = {}
    for case_id, issue, at, evidence in rows:
        since = closed.get(case_id)
        member = recorded_member(evidence)
        if member is None or (since is not None and (clock.as_utc(at) or since) < since):
            continue  # Written on an earlier close: the case was reopened since.
        ref = str(issue or "")
        out.setdefault(case_id, {}).setdefault(ref, replace(member, signal=ref.removeprefix("signal:")))
    return await _with_advisories(db, out)


async def recorded_members(db: AsyncSession, case: Any) -> dict[str, decision_subject.Member]:
    """The members of *case* recorded since it closed, by the signal they were (``signal:<id>``)."""
    return (await _records(db, [case])).get(case.id, {})


async def case_members(db: AsyncSession, cases: Sequence[Any]) -> dict[uuid.UUID, list[decision_subject.Member]]:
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
    out: dict[uuid.UUID, list[decision_subject.Member]] = {
        case.id: list(recorded.get(case.id, {}).values()) for case in cases
    }
    for row in rows:
        if f"signal:{row.id}" not in recorded.get(row.case_id, {}):
            out[row.case_id].append(decision_subject.member_of(row))
    return out


async def note_covered(db: AsyncSession, row: Any, before: Any, *, at: datetime, leaves: bool = False) -> None:
    """Record on the closed case of *row* what the signal said before a sighting changed the devices it names.

    *before* is its evidence at that time; *leaves*: the signal is about to leave the case. Once per signal and
    close. Reads nothing when neither applies. The caller commits.
    """
    from types import SimpleNamespace

    from app.models.ctem_case import OPEN_STATES, CtemCase, CtemCaseEvent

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
            actor=system_actor.SYSTEM_ACTOR,
            kind=COVERED_KIND,
            at=at,
            issue=issue,
            to_value=COMPARED if leaves else None,
            evidence=covered_record(decision_subject.member_of(said)),
        )
    )


def members_about(
    signal: Any, decision: decision_subject.Decision, fixes: Iterable[str]
) -> list[decision_subject.Member]:
    """The members of *decision* that answer for *signal*: the same subject, one of its CVEs, or its fix (pure)."""
    members: Sequence[decision_subject.Member] = decision.members.get("members") or ()
    if set(fixes).intersection(k for k in getattr(decision.case, "keys", None) or [] if isinstance(k, str)):
        return list(members)
    subject = decision_subject.subject_of(getattr(signal, "subject_kind", None), getattr(signal, "subject_ref", None))
    cves = set(case_keys.signal_cves(signal))
    return [m for m in members if (m.about == subject and subject[1]) or cves & m.cves]


async def coverage(
    db: AsyncSession, signal: Any, decisions: Sequence[decision_subject.Decision], fixes: Iterable[str]
) -> Reading:
    """Which of *decisions* hold the devices of *signal*, added up; *fixes* are the fix keys the signal names.

    The decisions held are those that cover a device, the first of them for each device. A signal that names no
    device is held only by a member about the same subject that named none either.
    """
    fixes = tuple(fixes)
    about = [(d, members_about(signal, d, fixes)) for d in decisions]
    about = [(d, members) for d, members in about if members]
    if not about:
        return Reading()
    devices = named_devices(signal.subject_kind, signal.subject_ref, signal.evidence, signal.decision)
    if not devices.names:
        subject = decision_subject.subject_of(signal.subject_kind, signal.subject_ref)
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
    "Reading",
    "case_members",
    "compares_devices",
    "coverage",
    "covered_record",
    "members_about",
    "note_covered",
    "recorded_member",
    "recorded_members",
]
