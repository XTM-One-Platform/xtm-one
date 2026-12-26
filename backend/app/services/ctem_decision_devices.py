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
from typing import TYPE_CHECKING, Any

from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.ctem_settled_devices import Devices, devices_covered, named_devices

if TYPE_CHECKING:
    from app.services.ctem_cases import AcceptedFlaws

#: The case event holding what a signal said when its case closed: ``issue`` the signal, ``evidence`` the record.
COVERED_KIND = "covered_devices"
#: Its ``to_value`` once no device of the signal is left to compare (#6728); empty while a comparison is owed.
COMPARED = "compared"
#: The ``issue`` of the one event of that kind that holds the flaws a risk was accepted for (#6726).
FLAWS_ISSUE = "flaws"
#: How many flaws or devices a refused merge names.
NAMES_MAX = 5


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
        facts=signal_facts(row.evidence, row.decision, row.trigger_path),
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
    from app.services import ctem_cases as rules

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
    )
    db.add(
        CtemCaseEvent(
            case_id=case.id,
            actor=rules.SYSTEM_ACTOR,
            kind=COVERED_KIND,
            at=at,
            issue=issue,
            to_value=COMPARED if leaves else None,
            evidence=covered_record(member_of(said)),
        )
    )


def holds_acceptance(case: Any, now: datetime) -> bool:
    """Whether *case* is an accepted risk whose end date, when it has one, is ahead of *now* (pure)."""
    from app.services import ctem_cases as rules

    until = rules.as_utc(getattr(case, "accepted_until", None))
    return getattr(case, "state", None) == "accepted_risk" and (until is None or until > now)


def source_issue_of(signal: Any) -> str:
    """The member id of the source issue *signal* records, ``""`` when it records none (pure)."""
    evidence = getattr(signal, "evidence", None)
    return str(evidence.get("source_issue") or "") if isinstance(evidence, dict) else ""


def signal_outside(flaws: AcceptedFlaws, signal: Any) -> list[str]:
    """The flaws *signal* names that the acceptance *flaws* does not cover (#6726, pure)."""
    from app.services import ctem_case_loop as loop
    from app.services.ctem_decided_hold import subject_of

    refs = (source_issue_of(signal), f"signal:{getattr(signal, 'id', '')}")
    return flaws.outside(loop.signal_cves(signal), refs, subject_of(signal.subject_kind, signal.subject_ref))


def _recorded_flaws(events: Sequence[Any], since: datetime | None) -> AcceptedFlaws | None:
    """The flaws recorded when the case was accepted, a member re-keyed since under both ids; ``None`` without one."""
    from app.services import ctem_cases as rules

    held: dict[str, Any] | None = None
    members: set[str] = set()
    for event in events:
        if since is not None and (rules.as_utc(event.at) or since) < since:
            continue
        if held is None and event.kind == COVERED_KIND and event.issue == FLAWS_ISSUE:
            try:
                held = json.loads(event.evidence or "")
                members = set(held["members"])
                held = {"cves": frozenset(held["cves"]), "subjects": frozenset((k, r) for k, r in held["subjects"])}
            except (KeyError, TypeError, ValueError):
                held = None
        elif held is not None and event.kind == "note" and event.from_value in members:
            members.add(event.to_value)
    return rules.AcceptedFlaws(held["cves"], frozenset(members), held["subjects"]) if held else None


def flaws_at(
    keys: Iterable[str], refs: Iterable[str], signals: Sequence[Any], events: Sequence[Any], since: datetime | None
) -> AcceptedFlaws:
    """The flaws a case held at *since*, now when ``None``, read from its history (pure).

    *refs* are its member ids of today and *events* its history, oldest first. A member whose first event is after
    *since* joined later; one with no event was there. A signal with no event of its own (it folded into a member)
    counts for the CVEs no later signal brought.
    """
    from app.services import ctem_case_loop as loop
    from app.services import ctem_cases as rules
    from app.services.ctem_decided_hold import subject_of

    def later(event: Any) -> bool:
        return since is not None and (rules.as_utc(event.at) or since) > since

    first: dict[str, bool] = {}
    for event in events:
        if event.kind in ("issue_added", "signal") and event.issue and event.to_value not in rules.SIGNAL_HELD:
            first.setdefault(event.issue, later(event))
    refs = set(refs)
    members = {ref for ref in refs if not first.get(ref, False)}
    held: list[Any] = []
    folded: list[Any] = []
    after: set[str] = set()
    for signal in signals:
        issue, ref = source_issue_of(signal), f"signal:{signal.id}"
        known = issue if issue in refs else ref
        if first.get(known, False):
            after.update(loop.signal_cves(signal))
        else:
            (held if known in first or known == issue else folded).append(signal)
    cves = {cve for signal in held for cve in loop.signal_cves(signal)}
    cves |= {cve for signal in folded for cve in loop.signal_cves(signal) if cve not in after}
    # A key taken later, by a merge or a moved target, was not decided on.
    taken = {
        k for e in events if e.kind in ("merge", "retargeted") and later(e) for k in (e.to_value or "").split(", ")
    }
    cves |= {cve for key in keys if key not in taken and (cve := loop.cve_of_key(key))}
    cves.update(loop.recorded_cves([e for e in events if not later(e)])["cve_ids"])
    subjects = {subject_of(s.subject_kind, s.subject_ref) for s in (*held, *folded)}
    return rules.AcceptedFlaws(frozenset(cves), frozenset(members), frozenset(s for s in subjects if s[1]))


async def accepted_flaws(
    db: AsyncSession, cases: Sequence[Any], *, deciding: bool = False
) -> dict[uuid.UUID, AcceptedFlaws]:
    """Per accepted case of *cases*, the flaws it held when it was accepted (#6726): three statements for all.

    The record written at the decision, else what the history shows since ``state_since``, which a new end date does
    not move. *deciding* reads what the cases hold now, for that record.
    """
    from app.models.ctem_case import CtemCaseEvent, CtemCaseIssue
    from app.models.ctem_signal import CtemSignal
    from app.services import ctem_case_loop as loop
    from app.services import ctem_cases as rules

    ids = [case.id for case in cases]
    if not ids:
        return {}
    kinds = (COVERED_KIND, "issue_added", "signal", "merge", "retargeted", loop.CVE_RECORD_KIND)
    rekeyed = and_(
        CtemCaseEvent.kind == "note", CtemCaseEvent.from_value.is_not(None), CtemCaseEvent.to_value.is_not(None)
    )
    event = CtemCaseEvent
    events: dict[uuid.UUID, list[Any]] = {case_id: [] for case_id in ids}
    columns = (event.case_id, event.kind, event.at, event.issue, event.from_value, event.to_value, event.evidence)
    read = select(*columns).where(event.case_id.in_(ids), or_(event.kind.in_(kinds), rekeyed)).order_by(event.at.asc())
    for row in (await db.execute(read)).all():
        events[row.case_id].append(row)
    refs: dict[uuid.UUID, list[str]] = {case_id: [] for case_id in ids}
    issue = CtemCaseIssue
    held = select(issue.case_id, issue.source, issue.external_id).where(issue.case_id.in_(ids))
    for case_id, source, external_id in (await db.execute(held)).all():
        refs[case_id].append(f"{source}:{external_id}")
    signals: dict[uuid.UUID, list[Any]] = {case_id: [] for case_id in ids}
    named = select(
        CtemSignal.id,
        CtemSignal.case_id,
        CtemSignal.subject_kind,
        CtemSignal.subject_ref,
        CtemSignal.subject_label,
        CtemSignal.evidence,
    ).where(CtemSignal.case_id.in_(ids))
    for row in (await db.execute(named)).all():
        signals[row.case_id].append(row)
    out: dict[uuid.UUID, AcceptedFlaws] = {}
    for case in cases:
        since = None if deciding else rules.as_utc(case.state_since)
        recorded = None if deciding else _recorded_flaws(events[case.id], since)
        out[case.id] = recorded or flaws_at(case.keys or [], refs[case.id], signals[case.id], events[case.id], since)
    return out


async def keep_flaws(db: AsyncSession, case: Any, *, now: datetime) -> None:
    """Record what the history of an accepted *case* shows it covers, once, before a merge moves other events there.

    Only for a case accepted before the record was written at the decision (#6726). The caller commits.
    """
    from app.models.ctem_case import CtemCaseEvent
    from app.services import ctem_cases as rules

    if not holds_acceptance(case, now):
        return
    since = rules.as_utc(case.state_since) or now
    event = CtemCaseEvent
    known = select(event.id).where(
        event.case_id == case.id, event.kind == COVERED_KIND, event.issue == FLAWS_ISSUE, event.at >= since
    )
    if (await db.execute(known.limit(1))).first() is None:
        await record_flaws(db, case, at=since, deciding=False)


async def record_flaws(db: AsyncSession, case: Any, *, at: datetime, deciding: bool = True) -> None:
    """Record on *case*, being accepted as a risk, the flaws it holds now (#6726). The caller commits."""
    from app.models.ctem_case import CtemCaseEvent
    from app.services import ctem_cases as rules

    flaws = (await accepted_flaws(db, [case], deciding=deciding))[case.id]
    said = {"cves": sorted(flaws.cves), "members": sorted(flaws.members), "subjects": sorted(flaws.subjects)}
    db.add(
        CtemCaseEvent(
            case_id=case.id,
            actor=rules.SYSTEM_ACTOR,
            kind=COVERED_KIND,
            at=at,
            issue=FLAWS_ISSUE,
            to_value=COMPARED,  # No device comparison is owed on this record (#6728).
            evidence=json.dumps(said),
        )
    )


def _some(names: Iterable[str]) -> str:
    listed = list(dict.fromkeys(names))
    return ", ".join(listed[:NAMES_MAX]) + (f" and {len(listed) - NAMES_MAX} more" if len(listed) > NAMES_MAX else "")


async def merge_refusal(db: AsyncSession, target: Any, sources: Sequence[Any], *, now: datetime) -> str:
    """Why *sources* cannot be merged into *target*, ``""`` when they can (#6726).

    A case accepted as a risk takes a merged case only when its acceptance covers every open flaw of it, and every
    device each of these flaws is on. A closed flaw asks for nothing. Reads nothing for any other surviving case.
    """
    from app.models.ctem_case import CtemCaseIssue
    from app.models.ctem_signal import CtemSignal
    from app.services import ctem_case_loop as loop

    if not holds_acceptance(target, now):
        return ""
    ids = [case.id for case in sources]
    flaws = (await accepted_flaws(db, [target]))[target.id]
    rows = (await db.execute(select(CtemCaseIssue).where(CtemCaseIssue.case_id.in_(ids)))).scalars()
    state: dict[tuple[Any, str], bool] = {(r.case_id, f"{r.source}:{r.external_id}"): r.open for r in rows}
    signals = list((await db.execute(select(CtemSignal).where(CtemSignal.case_id.in_(ids)))).scalars())
    outside: list[str] = []
    told: set[tuple[Any, str]] = set()
    asked: list[Any] = []
    for signal in signals:
        refs = [(signal.case_id, ref) for ref in (source_issue_of(signal), f"signal:{signal.id}") if ref]
        told.update(refs)
        # The source issue says whether the flaw is open: its signal's own row stays open when the source closes it.
        if not next((state[ref] for ref in refs if ref in state), True):
            continue
        asked.append(signal)
        outside += signal_outside(flaws, signal)
    untold = {ref for (case, ref), is_open in state.items() if is_open and (case, ref) not in told} - flaws.members
    if untold:
        # The signal of an issue may be in no case, or in another one: it still says which flaw this is.
        recorded = select(CtemSignal).where(
            CtemSignal.organization_id == target.organization_id,
            CtemSignal.source_provider.in_({ref.partition(":")[0] for ref in untold}),
            CtemSignal.source_external_id.in_({ref.partition(":")[2] for ref in untold}),
        )
        for signal in (await db.execute(recorded)).scalars():
            if (ref := source_issue_of(signal)) in untold:
                told.add((None, ref))
                asked.append(signal)
                outside += signal_outside(flaws, signal)
    unnamed = sum((None, ref) not in told for ref in untold)
    devices: list[str] = []
    members = (await case_members(db, [target])).get(target.id, [])
    members = [m for m in members if (m.cves & flaws.cves) or m.about in flaws.subjects]
    prefix = loop.DEVICE_KEY_PREFIX
    members += [
        Member(("asset", key[len(prefix) :]), flaws.cves, Devices((key[len(prefix) :],)), {})
        for key in target.keys or []
        if key.startswith(prefix)
    ]
    decision = Decision(target, {"members": members}, accepted=True)
    for signal in asked:
        if not compares_devices(signal, loop.fix_of(signal).key):
            continue
        named = named_devices(signal.subject_kind, signal.subject_ref, signal.evidence, signal.decision)
        about = [m.devices for m in members_about(signal, decision, ())]
        covered = await devices_covered(db, target.organization_id, named, [about])
        if covered is None:
            return "The case to keep is accepted as a risk, and the inventory could not be read. Try again later."
        devices += [name for name, by in covered.items() if not by]
    if not outside and not devices and not unnamed:
        return ""
    what = "; ".join(
        part
        for part in (
            f"open flaws {_some(outside)}" if outside else "",
            f"open issues that name no flaw ({unnamed})" if unnamed else "",
            f"devices {_some(devices)}" if devices else "",
        )
        if part
    )
    return (
        f"The case to keep is accepted as a risk, and its acceptance does not cover: {what}. "
        "Keep the cases apart, or keep an open case instead."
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
    "accepted_flaws",
    "case_members",
    "compares_devices",
    "coverage",
    "covered_record",
    "flaws_at",
    "holds_acceptance",
    "keep_flaws",
    "member_of",
    "members_about",
    "merge_refusal",
    "note_covered",
    "record_flaws",
    "recorded_member",
    "signal_outside",
    "source_issue_of",
]
