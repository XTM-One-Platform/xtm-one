# SPDX-License-Identifier: Apache-2.0

"""#7583: which closed cases answer for the flaw a code finding names, and for the place it was found in.

A dependency finding with no CVE and no fixed version is keyed on its package, and a package holds several flaws. One
upgrade may fix them all, so an open case takes them; a closed one answers only for those it held. Read by the #5902 hold
(:mod:`app.services.ctem.scoping.settled_relevance`) and the #5961 hold (:mod:`app.services.ctem.scoping.decided_hold`):

- :func:`closes_about`: the closes of the key that covered every flaw the finding names. A flaw is covered by a member
  that names one of its ids, by a CVE the case recorded for its advisory, or by the CVE of its key;
- :func:`where_covered`: which of them covered the repository or the image the finding sits on. A source's own ids are no
  name (:mod:`app.services.ctem.assets.finding_subject`): it may keep one per scanned branch, so a new id on a known
  repository is another branch, compared with those the relevance record covers;
- :func:`never_covered`: whether a finding is held for a flaw its case never covered.

Doubt is never a hold: each answers why the finding goes on to a case.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any

from sqlalchemy import String, cast, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.ctem.assets import finding_subject
from app.services.ctem.assets.settled_devices import Devices, devices_outside, named_devices
from app.services.ctem.core import folded_text, relevance_records
from app.services.ctem.risks import advisory_names, case_keys, decision_subject
from app.services.ctem.scoping import (
    advisory_members,
    case_relevance,
    decision_devices,
    join_keys,
    pending_events,
    same_upgrade,
)

#: The resolution of a case a person closed by decision (``resolved_sighting.HOLDING_RESOLUTIONS``).
CLOSED_BY_DECISION = "closed_by_decision"
#: The closes that answer for a flaw; any other resolution of the key leaves it open to a new case.
_ANSWERING: tuple[str, ...] = (same_upgrade.NOT_RELEVANT, CLOSED_BY_DECISION)


@dataclass(frozen=True)
class FlawClose:
    """A closed case that covered every flaw of a finding.

    *members* are all its signals, *about* those on each flaw: none when only a CVE the case recorded tells the flaw is
    covered and its members name several, so where it was covered is not known.
    """

    case: Any
    members: tuple[decision_subject.Member, ...]
    about: tuple[tuple[decision_subject.Member, ...], ...]


@dataclass(frozen=True)
class FlawReading:
    """The *closes* of one kind that covered the flaws of a finding, newest first; *why* none did, when a close did not.

    *cases* are the closes read.
    """

    closes: tuple[FlawClose, ...] = ()
    cases: tuple[Any, ...] = ()
    why: str = ""

    @property
    def kind(self) -> str:
        return str(self.closes[0].case.resolution_kind or "") if self.closes else ""


@dataclass(frozen=True)
class Place:
    """The closes that covered the place of a finding, or *why* none did. *unread*: the inventory could not be read.

    *branch* is the branch they covered under another id of the source, as written.
    """

    held: tuple[FlawClose, ...] = ()
    why: str = ""
    branch: str = ""
    unread: bool = False


def resolved_on(organization_id: uuid.UUID, vertical: str, wanted: Sequence[str]) -> Any:
    """The resolved, non-demo cases that may hold one of *wanted*, newest close first."""
    from app.models.ctem_case import CtemCase

    return (
        select(CtemCase)
        .where(
            CtemCase.organization_id == organization_id,
            CtemCase.vertical == vertical,
            CtemCase.state == "resolved",
            CtemCase.demo.is_(False),
            or_(*(cast(CtemCase.keys, String).contains(f'"{k}"') for k in wanted)),
        )
        .order_by(CtemCase.state_since.desc())
    )


def _wanted(signal: Any, keys: Sequence[str]) -> list[str]:
    """*keys*, and the key of the package when the finding is keyed on its CVE: a case may know it by its advisory."""
    wanted = [k for k in dict.fromkeys(keys) if k]
    if any(k.startswith("patch:vulnerability/") for k in wanted) and (ref := case_keys.norm(signal.subject_ref)):
        wanted.append(pending_events.bounded_key(f"patch:{advisory_names.CODE_KIND}/{ref}"))
    return list(dict.fromkeys(wanted))


async def _recorded(db: AsyncSession, cases: Sequence[Any]) -> dict[uuid.UUID, frozenset[str]]:
    """Per case, the CVEs it is known to be about beside those its members name: its key and its ``cve_record`` events."""
    from app.models.ctem_case import CtemCaseEvent

    rows = await db.execute(
        select(CtemCaseEvent).where(
            CtemCaseEvent.case_id.in_([case.id for case in cases]),
            CtemCaseEvent.kind == case_relevance.CVE_RECORD_KIND,
        )
    )
    events: dict[uuid.UUID, list[Any]] = {}
    for event in rows.scalars():
        events.setdefault(event.case_id, []).append(event)
    return {
        case.id: frozenset(
            {cve.upper() for cve in case_relevance.recorded_cves(events.get(case.id, []))["cve_ids"]}
            | {cve for key in case.keys or [] if (cve := case_keys.cve_of_key(key))}
        )
        for case in cases
    }


def _close(
    case: Any, members: Sequence[decision_subject.Member], recorded: frozenset[str], flaws: Sequence[frozenset[str]]
) -> FlawClose | None:
    """*case* as the close of every one of *flaws*, ``None`` when it did not cover one (pure)."""
    about: list[tuple[decision_subject.Member, ...]] = []
    for flaw in flaws:
        named = tuple(m for m in members if flaw & m.advisories)
        if not named:
            if not flaw & recorded:
                return None
            # The recorded CVE is that of an advisory of the case: of its only one, or nobody knows which.
            named = tuple(members) if len({m.advisories for m in members}) == 1 else ()
        about.append(named)
    return FlawClose(case, tuple(members), tuple(about))


async def _covering(db: AsyncSession, cases: Sequence[Any], flaws: Sequence[frozenset[str]]) -> list[FlawClose]:
    if not cases:
        return []
    members = await decision_devices.case_members(db, cases)
    recorded = await _recorded(db, cases)
    read = (_close(case, members.get(case.id, []), recorded[case.id], flaws) for case in cases)
    return [close for close in read if close is not None]


def _named(flaws: Sequence[frozenset[str]]) -> str:
    return ", ".join(" / ".join(sorted(flaw)) for flaw in flaws)


async def closes_about(db: AsyncSession, signal: Any, *, vertical: str, keys: tuple[str, ...]) -> FlawReading | None:
    """The closes that answer for the flaws *signal* names; ``None`` when it names none, or is no code finding.

    Every close of *keys* is read, back to the last case resolved another way. The newest that covered the flaws says
    which kind of close answers, and the earlier ones of that kind add up, back to one of the other kind.
    """
    flaws = advisory_names.flaws_of(signal)
    if not flaws:
        return None
    wanted = _wanted(signal, keys)
    cases: list[Any] = []
    for case in (await db.execute(resolved_on(signal.organization_id, vertical, wanted))).scalars() if wanted else ():
        if not any(k in wanted for k in join_keys.join_keys(case)):
            continue
        if case.resolution_kind not in _ANSWERING:
            break
        cases.append(case)
    closes: list[FlawClose] = []
    for close in await _covering(db, cases, flaws):
        if closes and close.case.resolution_kind != closes[0].case.resolution_kind:
            break
        closes.append(close)
    why = f"resolved case {cases[0].id} closed this package without {_named(flaws)}" if cases and not closes else ""
    return FlawReading(tuple(closes), tuple(cases), why)


async def never_covered(
    db: AsyncSession, signal: Any, *, vertical: str, keys: tuple[str, ...], case_id: object
) -> bool:
    """Whether the closed case *case_id*, which holds *signal*, and every close of *keys* left out a flaw it names.

    False when it names none, or when there is no closed case left to compare.
    """
    from app.models.ctem_case import CtemCase

    reading = await closes_about(db, signal, vertical=vertical, keys=keys)
    if reading is None or reading.closes:
        return False
    try:
        holding = await db.get(CtemCase, uuid.UUID(str(case_id)))
    except ValueError:
        holding = None
    if holding is None or holding.id in {case.id for case in reading.cases}:
        return bool(reading.cases)
    return not await _covering(db, [holding], advisory_names.flaws_of(signal))


def _site(signal: Any) -> tuple[Devices, frozenset[str], frozenset[str]]:
    """``(places, repositories, ids)`` of *signal*: what it sits on by name, and its source's own ids for it (pure).

    A finding its source names by an id alone is compared on that id.
    """
    devices = named_devices(signal.subject_kind, signal.subject_ref, signal.evidence, signal.decision)
    subject = finding_subject.subject_of(signal.source_provider, signal.evidence)
    if subject is None:
        return devices, frozenset(), frozenset()
    named = frozenset(folded_text.fold(n) for n in (*subject.repositories, subject.image) if n)
    ids = frozenset(folded_text.fold(i) for i in subject.ids)
    other = ids | {folded_text.fold(n) for n in subject.bare_names}
    names = tuple(
        n for n in devices.names if n in named or not (n in other or (subject.digits_are_ids and n.isdigit()))
    )
    return (replace(devices, names=names), named, ids) if names else (devices, frozenset(), frozenset())


def covered_there(
    record: Mapping[str, Any] | None, members: Sequence[decision_subject.Member], repositories: frozenset[str]
) -> set[str]:
    """The branches of *repositories* the relevance *record* of a case covers (pure).

    A branch the record gives a signal is of the repository of that signal. One it only lists may be of any repository
    of the case, so it counts when the case has no other.
    """
    there = [m for m in members if repositories.intersection(m.devices.names)]
    if there and len(there) == len(members):
        return relevance_records.covered_branches(record)
    counted = relevance_records.counted_signals(record)
    return {branch for m in there if (branch := counted.get(m.signal, ""))}


async def where_covered(
    db: AsyncSession,
    signal: Any,
    closes: Sequence[FlawClose],
    *,
    records: Mapping[uuid.UUID, Mapping[str, Any] | None] | None = None,
) -> Place:
    """Which of *closes* covered the place *signal* was found in, for each flaw it names.

    With *records*, the relevance record of each, another branch of a repository is another place unless the record
    covers it; without, the repository is the place.
    """
    places, repositories, ids = _site(signal)
    subject = decision_subject.subject_of(signal.subject_kind, signal.subject_ref)
    evidence = signal.evidence if isinstance(signal.evidence, dict) else {}
    branch = " ".join(str(evidence.get(advisory_members.SOURCE_BRANCH_EVIDENCE) or "").split())
    held: dict[uuid.UUID, FlawClose] = {}
    by_branch = False
    for index in range(len(closes[0].about) if closes else 0):
        why = f"resolved case {closes[0].case.id} did not cover {', '.join(places.names) or 'a finding with no place'}"
        found = False
        for close in closes:
            members = close.about[index]
            if not places.names:
                if any(m.about == subject and not m.devices.names for m in members):
                    held[close.case.id], found = close, True
                    break
                continue
            outside = await devices_outside(db, signal.organization_id, places, [m.devices for m in members])
            if outside is None:
                return Place(held=(close,), unread=True)
            if outside:
                continue
            known = {value for m in members for value in (*m.devices.names, *m.devices.ids)}
            if records is not None and not ids <= known:
                where = ", ".join(places.names)
                if not branch:
                    why = f"resolved case {close.case.id} covered {where}, but the branch could not be read"
                    continue
                covered = covered_there(records.get(close.case.id), close.members, repositories)
                if relevance_records.branch_key(branch) not in covered:
                    why = f"resolved case {close.case.id} did not cover branch {branch} of {where}"
                    continue
                by_branch = True
            held[close.case.id], found = close, True
            break
        if not found:
            return Place(why=why)
    return Place(held=tuple(held.values()), branch=branch if by_branch else "")


__all__ = [
    "CLOSED_BY_DECISION",
    "FlawClose",
    "FlawReading",
    "Place",
    "closes_about",
    "covered_there",
    "never_covered",
    "resolved_on",
    "where_covered",
]
