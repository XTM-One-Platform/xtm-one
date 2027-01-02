# SPDX-License-Identifier: Apache-2.0

"""#5902: a fix key settled below the relevance bar never reopens a case on a signal with no new fact.

Scoping closes a patch case ``resolved`` / ``not_relevant`` when the Threat Relevance Analyst
scored its threat under the bar (``below_bar_settled``) and stores the verdict as a ``relevance``
event (#5329). Per-device vulnerability signals (Defender) keep arriving one at a time after that
close, each with the same facts. Before #5902 each of them opened a new case on the same key, with
a new loop run, gate and closing note, because the hold of #5618 reads passive sightings only and
``not_relevant`` is not one of its holding resolutions. The rule, read under the key lock by
:func:`app.services.ctem.cases.case_open.open_from_signal` when no open case holds the key and the #5618
hold did not apply:

- :func:`settled_case_for_key`: the newest resolved case of the key, when its resolution is
  ``not_relevant`` (a newer case resolved another way leaves the key unsettled);
- :func:`settled_record`: the newest relevance record of that case, when it says not relevant (its
  ``relevant`` verdict, else its score under its bar); a case closed ``not_relevant`` with no
  record (an exposure proof, a person's dismissal) is not settled by relevance and opens as before.
  ``below_bar_settled: false`` (#6685) says a fact nobody read could lift the score to the bar: the close then
  stands for the devices it covered, not for the key;
- :func:`~app.services.ctem.risks.new_facts.new_relevance_fact`: whether the signal brings a fact the settled verdict did not weigh:
  a KEV flag (or exploited in the wild) none of the case's members carried, a PIR match none
  carried, a proof of exploitation (a proving path or verdict), a CVSS that rises by
  :data:`~app.services.ctem.risks.new_facts.CVSS_STEP` or more over the members' highest, an EPSS by :data:`~app.services.ctem.risks.new_facts.EPSS_STEP` or more. A
  score is compared with the members' highest from the same source (#6438): two sources that rate one
  flaw differently are no new fact. A score when the members held none from any source counts as new:
  an unknown baseline never hides a fact;
- :func:`settled_cases`: the settled case or cases that hold the signal. A device signal naming several
  CVEs is held only when every one of them is settled (#6438): its key names the device or the shared
  fix, never its flaws, so one CVE no settled case weighed opens a case;
- :func:`read_hold`: whether nothing new came, per case (#6685). On a settled score, or a record without the
  flag, another device changes nothing, but for a known exploited flaw: an affected version proven on a device no
  close covered is new. On a score that is not settled, any device no close covered is new. The devices covered
  are those of every ``not_relevant`` close of the key back to the last case resolved another way
  (:func:`closes_for_key`, :mod:`app.services.ctem.assets.settled_devices`);
- a code finding that names an advisory (#7583) is answered by the closes that covered that advisory alone, its key
  naming the package: :mod:`app.services.ctem.scoping.flaw_closes`. On a score that is not settled, the repository and the
  branch are compared, never the source's own id for them;
- :func:`hold_on_settled`: no new fact, so no case and no gate: the signal goes to the watchlist and each case
  records it in its history (a ``signal`` event, no state change, no member added). The reason code says what
  holds it: ``settled_not_relevant``, ``not_relevant_same_devices``, or ``not_relevant_several_cases`` when its
  CVEs are held for both. Active or passive does not matter: the verdict is about relevance, not exposure. A later
  signal is decided again.

The caller commits.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ctem_signal import HOLD_RULE_KEY
from app.services.ctem.assets import settled_devices
from app.services.ctem.core import system_actor
from app.services.ctem.risks import case_events, case_keys, decision_subject, new_facts
from app.services.ctem.scoping import (
    admission,
    case_relevance,
    decision_devices,
    fix_resolution,
    flaw_closes,
    open_cases,
    same_upgrade,
    settled_flags,
)
from app.services.ctem.scoping import join_keys as ctem_join_keys
from app.services.ctem.signals import case_link

logger = logging.getLogger(__name__)


def settled_score(record: dict[str, Any] | None) -> tuple[bool, Any, Any]:
    """``(settled, score, bar)`` of a relevance record: settled when it says not relevant (pure)."""
    if not isinstance(record, dict):
        return False, None, None
    score, bar, verdict = record.get("score"), record.get("bar"), record.get("relevant")
    figure, floor = new_facts.number(score), new_facts.number(bar)
    if verdict is None and figure is not None and floor is not None:
        verdict = figure >= floor
    return verdict is False, score, bar


async def settled_case_for_key(
    db: AsyncSession, organization_id: uuid.UUID, vertical: str, keys: tuple[str, ...]
) -> Any:
    """The newest resolved, non-demo case holding one of *keys*, when it resolved ``not_relevant``."""
    wanted = [k for k in dict.fromkeys(keys) if k]
    if not wanted:
        return None
    for case in (await db.execute(flaw_closes.resolved_on(organization_id, vertical, wanted).limit(5))).scalars():
        if any(k in wanted for k in ctem_join_keys.join_keys(case)):
            return case if case.resolution_kind == same_upgrade.NOT_RELEVANT else None
    return None


async def closes_for_key(
    db: AsyncSession, organization_id: uuid.UUID, vertical: str, keys: tuple[str, ...], *, kind: str = ""
) -> list[Any]:
    """Every close of *keys* resolved *kind*, newest first, back to the last case resolved another way (#6685).

    *kind* is ``not_relevant`` when none is given.
    """
    wanted = [k for k in dict.fromkeys(keys) if k]
    out: list[Any] = []
    for case in (
        (await db.execute(flaw_closes.resolved_on(organization_id, vertical, wanted))).scalars() if wanted else ()
    ):
        if not any(k in wanted for k in ctem_join_keys.join_keys(case)):
            continue
        if case.resolution_kind != (kind or same_upgrade.NOT_RELEVANT):
            break
        out.append(case)
    return out


async def settled_record(db: AsyncSession, case: Any) -> dict[str, Any] | None:
    """The newest relevance record of *case*, ``None`` when it has none or it is unreadable.

    A record without ``below_bar_settled`` takes it from an earlier one with the same score and bar (#6685), and a
    scoring run keeps the first flag recorded for it (#7177), as the close guard reads it
    (``ctem_not_relevant_close``).
    """
    from app.models.ctem_case import CtemCaseEvent

    rows = list(
        (
            await db.execute(
                select(CtemCaseEvent)
                .where(CtemCaseEvent.case_id == case.id, CtemCaseEvent.kind == case_relevance.RELEVANCE_KIND)
                # #6450: its own first: a record a merge moved in carries the folded case in ``from_value``.
                .order_by(CtemCaseEvent.from_value.is_not(None), CtemCaseEvent.at.desc())
            )
        ).scalars()
    )
    record = case_relevance.relevance_of(getattr(rows[0], "evidence", None)) if rows else None
    if record is None:
        return None
    origin = getattr(rows[0], "from_value", None)
    same = [
        case_relevance.relevance_of(getattr(r, "evidence", None))
        for r in rows[1:]
        if getattr(r, "from_value", None) == origin
    ]
    flag = settled_flags.settled_flag([r for r in reversed(same) if r], record)
    return record if flag is None else {**record, "below_bar_settled": flag}


def known_facts(rows: Iterable[tuple[Any, Any, Any, Any]]) -> dict[str, Any]:
    """What signals carried, each ``(evidence, decision, trigger path, provider)``, added up (:func:`~app.services.ctem.risks.new_facts.add_up`, pure)."""
    return new_facts.add_up(
        new_facts.signal_facts(evidence, decision, path, provider) for evidence, decision, path, provider in rows
    )


async def member_facts(db: AsyncSession, *cases: Any) -> dict[str, Any]:
    """What the members of *cases* carried (:func:`known_facts`)."""
    from app.models.ctem_signal import CtemSignal

    columns = (CtemSignal.evidence, CtemSignal.decision, CtemSignal.trigger_path, CtemSignal.source_provider)
    rows = [row for c in cases for row in (await db.execute(select(*columns).where(CtemSignal.case_id == c.id))).all()]
    return known_facts((evidence, decision, path, provider) for evidence, decision, path, provider in rows)


async def member_cves(db: AsyncSession, case: Any) -> set[str]:
    """Every CVE id the members of *case* name, upper case (#6438)."""
    from app.models.ctem_signal import CtemSignal

    rows = (
        await db.execute(
            select(CtemSignal.evidence, CtemSignal.subject_ref, CtemSignal.subject_label).where(
                CtemSignal.case_id == case.id
            )
        )
    ).all()
    return {cve for row in rows for cve in case_keys.signal_cves(row)}


def several_cves(signal: Any, keys: tuple[str, ...]) -> list[str]:
    """The CVEs of a device signal naming several, whose key names its device or their fix, else ``[]`` (#6438, pure)."""
    if getattr(signal, "subject_kind", None) != "asset" or not keys:
        return []
    if not keys[0].startswith((case_keys.DEVICE_KEY_PREFIX, fix_resolution.FIX_KEY_PREFIX)):
        return []
    cves = case_keys.signal_cves(signal)
    return cves if len(cves) > 1 else []


@dataclass(frozen=True)
class SettledKey:
    """A case closed not relevant that answers for *keys*; *cve* when only its members naming that CVE count.

    *about* are the closes that covered the advisory of a code finding, *case* the first of them (#7583).
    """

    case: Any
    keys: tuple[str, ...]
    cve: str = ""
    about: tuple[flaw_closes.FlawClose, ...] = ()


@dataclass(frozen=True)
class Held:
    """One case that holds a signal: on its settled score, else (#6685) on the devices already covered."""

    case: Any
    settled: bool
    score: Any
    bar: Any


@dataclass(frozen=True)
class HoldReading:
    """What :func:`read_hold` read: the cases that hold the signal, none when it goes on to a case.

    *why* is the new fact, *new_device* that it is a device no close covered. *unread*: the devices could not be
    compared, so nothing is decided. *note* says to the case that opens what the closed one did not cover, *branch* is
    the branch a close covered under another id of the source (#7583).
    """

    held: tuple[Held, ...] = ()
    why: str = ""
    new_device: bool = False
    unread: bool = False
    known_exploited: bool = False
    note: str = ""
    branch: str = ""


async def settled_cases(
    db: AsyncSession,
    signal: Any,
    *,
    vertical: str,
    keys: tuple[str, ...],
    about: flaw_closes.FlawReading | None = None,
) -> list[SettledKey]:
    """The cases that closed what *signal* names not relevant; ``[]`` when any of it is not closed that way.

    One case, found on *keys*, but for a device signal naming several CVEs (:func:`several_cves`): then
    every CVE needs its own (#6438). A CVE is settled by the newest resolved case of its CVE key, else by
    the settled case of the signal's own key when a member of that case names the CVE. A CVE an open case
    works is not settled. With *about* (:func:`flaw_closes.closes_about`), the closes that covered the flaw answer.
    """
    if about is not None:
        found_about = about.kind == same_upgrade.NOT_RELEVANT
        return [SettledKey(about.closes[0].case, keys, about=about.closes)] if found_about else []
    organization_id = signal.organization_id
    cves = several_cves(signal, keys)
    if not cves:
        case = await settled_case_for_key(db, organization_id, vertical, keys)
        return [] if case is None else [SettledKey(case, keys)]
    worked = {
        case_keys.canonical_key(key)
        for case in await open_cases.read_open_cases(db, organization_id, vertical)
        for key in ctem_join_keys.join_keys(case)
    }
    found: list[SettledKey] = []
    for cve in cves:
        key = f"patch:vulnerability/{cve.lower()}"
        if key in worked:
            return []
        case = await settled_case_for_key(db, organization_id, vertical, (key,))
        if case is not None:
            found.append(SettledKey(case, (key,)))
            continue
        # The CVE key is read too, so a newer case that closed this CVE another way leaves it unsettled.
        case = await settled_case_for_key(db, organization_id, vertical, (key, *keys))
        if case is None or cve not in await member_cves(db, case):
            return []
        found.append(SettledKey(case, (key, *keys), cve))
    return found


async def _closes(db: AsyncSession, signal: Any, vertical: str, found: SettledKey) -> list[Any]:
    """The closes that answer for *found*, its own case first."""
    if found.about:
        return [close.case for close in found.about]
    closes = await closes_for_key(db, signal.organization_id, vertical, found.keys)
    return [found.case, *(c for c in closes if c.id != found.case.id)]


async def _uncovered(db: AsyncSession, signal: Any, closes: Sequence[Any], cve: str) -> tuple[str, ...] | None:
    """The devices of *signal* no close of *closes* covered; ``None`` when the inventory cannot be read.

    A signal that names no device is covered only by a member about the same subject that named none either; its
    subject is answered otherwise.
    """
    by_case = await decision_devices.case_members(db, closes)
    members = [(m.about, m.devices) for held in by_case.values() for m in held if not cve or cve in m.cves]
    devices = settled_devices.named_devices(signal.subject_kind, signal.subject_ref, signal.evidence, signal.decision)
    if devices.names:
        return await settled_devices.devices_outside(
            db, signal.organization_id, devices, [named for _, named in members]
        )
    subject = decision_subject.subject_of(signal.subject_kind, signal.subject_ref)
    return () if any(about == subject and not named.names for about, named in members) else (subject[1] or "?",)


async def read_hold(db: AsyncSession, signal: Any, *, vertical: str, keys: tuple[str, ...]) -> HoldReading:
    """Whether the cases of :func:`settled_cases` hold *signal*; writes nothing.

    Every case must say not relevant and meet no new fact. The devices are compared last, and only when they decide.
    """
    read: list[tuple[SettledKey, Held, list[Any]]] = []
    exploited = new_facts.signal_facts(signal.evidence, signal.decision, signal.trigger_path, signal.source_provider)[
        "kev"
    ]
    about = await flaw_closes.closes_about(db, signal, vertical=vertical, keys=keys)
    if about is not None and not about.closes:
        return HoldReading(why=about.why, note=about.why)
    for found in await settled_cases(db, signal, vertical=vertical, keys=keys, about=about):
        record = await settled_record(db, found.case)
        below, score, bar = settled_score(record)
        if not below:
            return HoldReading()
        settled = (record or {}).get("below_bar_settled") is not False
        closes = [found.case] if settled else await _closes(db, signal, vertical, found)
        known = await member_facts(db, *closes)
        why = new_facts.new_relevance_fact(signal, known)
        if why:
            return HoldReading(why=why)
        exploited = exploited or known["kev"]
        read.append((found, Held(found.case, settled, score, bar), closes))
    proven = settled_devices.affected_names(signal) if exploited else frozenset()
    unread, branch = False, ""
    standing: list[Held] = []
    for found, held, closes in read:
        standing.append(held)
        if held.settled and not proven:
            continue
        if found.about:
            records = {close.case.id: await settled_record(db, close.case) for close in found.about}
            place = await flaw_closes.where_covered(db, signal, found.about, records=records)
            if place.why:
                return HoldReading(why=place.why, new_device=True, note=place.why)
            unread, branch = place.unread, place.branch
            if not held.settled:
                # The close that covered the place holds it, which may not be the newest.
                standing[-1:] = [Held(close.case, False, held.score, held.bar) for close in place.held]
            continue
        covering = await _closes(db, signal, vertical, found) if held.settled else closes
        outside = await _uncovered(db, signal, covering, found.cve)
        if outside is None:
            unread = True
        elif held.settled and proven.intersection(outside):
            return HoldReading(why="an affected version proven on a device no close covered", new_device=True)
        elif not held.settled and outside:
            return HoldReading(why="a device no close covered, the score not settled", new_device=True)
    return HoldReading(tuple(standing), unread=unread, known_exploited=exploited, branch=branch)


def write_hold(signal: Any, reading: HoldReading, now: datetime) -> None:
    """Put *signal* on the watchlist with the reason *reading* gives, true for each case that holds it (#6685)."""
    settled = [h for h in reading.held if h.settled]
    covered = [h for h in reading.held if not h.settled]

    def names(held: Iterable[Held]) -> str:
        return ", ".join(dict.fromkeys(str(h.case.id) for h in held))

    if not covered:
        code = admission.SETTLED_NOT_RELEVANT_CODE
        reason = f"settled below the relevance bar on resolved case {names(settled)}, no new fact"
    elif not settled:
        code = admission.NOT_RELEVANT_SAME_DEVICES_CODE
        where = f"branch {reading.branch}, which" if reading.branch else "the devices"
        reason = f"{where} resolved case {names(covered)} closed as not relevant, no new fact"
    else:
        code = admission.NOT_RELEVANT_SEVERAL_CODE
        reason = (
            f"no new fact: settled below the relevance bar on resolved case {names(settled)}, "
            f"the devices resolved case {names(covered)} closed as not relevant"
        )
    first = reading.held[0]
    closed = getattr(first.case, "state_since", None)
    params: dict[str, Any] = {
        "case_id": str(first.case.id),
        "resolved": closed.date().isoformat() if isinstance(closed, datetime) else "",
        # The steps the next step sentence states, so the words follow the rule (#5926 UX r1 B2).
        "cvss_step": new_facts.CVSS_STEP,
        "epss_step": new_facts.EPSS_STEP,
    }
    if not covered:
        params.update(score=first.score, bar=first.bar)
    if reading.known_exploited:
        params["known_exploited"] = 1
    decision = signal.decision if isinstance(signal.decision, dict) else {}
    signal.state = "watchlist"
    signal.decision = {
        **decision,
        "outcome": "watchlist",
        "state": "watchlist",
        "reason": reason[: case_events.COLUMN_MAX],
        "reason_code": code,
        "reason_params": params,
        HOLD_RULE_KEY: new_facts.hold_rule(signal),
    }
    signal.updated_at = now


async def hold_on_settled(
    db: AsyncSession,
    signal: Any,
    *,
    vertical: str,
    keys: tuple[str, ...],
    now: datetime,
    notes: list[str] | None = None,
) -> Any:
    """Keep a signal with no new fact off a new case on a key closed not relevant; the case, else ``None``.

    Each case of :func:`read_hold` records the signal. When the devices could not be compared, the case is
    answered and the signal left confirmed with no case, so the next sweep decides it (#6685). The caller holds the
    key lock and commits. *notes* gets what the case that opens is told of the closed one (#7583).
    """
    reading = await read_hold(db, signal, vertical=vertical, keys=keys)
    if not reading.held:
        if reading.why:
            logger.info("CTEM #5902: signal %s opens past its not relevant close (%s)", signal.id, reading.why)
        if notes is not None and reading.note:
            notes.append(reading.note)
        return None
    first = reading.held[0].case
    if reading.unread:
        logger.info("CTEM #6685: signal %s waits, its devices not compared with case %s", signal.id, first.id)
        return first
    write_hold(signal, reading, now)
    for held in {h.case.id: h for h in reading.held}.values():
        place = f"on branch {reading.branch}" if reading.branch else "on the same devices"
        why = "settled below the relevance bar" if held.settled else f"closed as not relevant {place}"
        db.add(
            case_events.case_event(
                held.case.id,
                system_actor.SYSTEM_ACTOR,
                "signal",
                now,
                issue=f"{case_link.SIGNAL_SOURCE}:{signal.id}",
                to_value=case_link.SIGNAL_HELD_CLOSED,
                reason=f"{why}, no new fact: case kept resolved (#5902)",
            )
        )
    return first


__all__ = [
    "Held",
    "HoldReading",
    "closes_for_key",
    "hold_on_settled",
    "known_facts",
    "member_cves",
    "member_facts",
    "read_hold",
    "settled_case_for_key",
    "settled_cases",
    "settled_record",
    "settled_score",
    "several_cves",
    "write_hold",
]
