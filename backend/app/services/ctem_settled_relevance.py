# SPDX-License-Identifier: Apache-2.0

"""#5902: a fix key settled below the relevance bar never reopens a case on a signal with no new fact.

Scoping closes a patch case ``resolved`` / ``not_relevant`` when the Threat Relevance Analyst
scored its threat under the bar (``below_bar_settled``) and stores the verdict as a ``relevance``
event (#5329). Per-device vulnerability signals (Defender) keep arriving one at a time after that
close, each with the same facts. Before #5902 each of them opened a new case on the same key, with
a new loop run, gate and closing note, because the hold of #5618 reads passive sightings only and
``not_relevant`` is not one of its holding resolutions. The rule, read under the key lock by
:func:`app.services.ctem_case_loop.open_from_signal` when no open case holds the key and the #5618
hold did not apply:

- :func:`settled_case_for_key`: the newest resolved case of the key, when its resolution is
  ``not_relevant`` (a newer case resolved another way leaves the key unsettled);
- :func:`settled_record`: the newest relevance record of that case, when it says not relevant (its
  ``relevant`` verdict, else its score under its bar); a case closed ``not_relevant`` with no
  record (an exposure proof, a person's dismissal) is not settled by relevance and opens as before.
  ``below_bar_settled: false`` (#6685) says a fact nobody read could lift the score to the bar: the close then
  stands for the devices it covered, not for the key;
- :func:`new_relevance_fact`: whether the signal brings a fact the settled verdict did not weigh:
  a KEV flag (or exploited in the wild) none of the case's members carried, a PIR match none
  carried, a proof of exploitation (a proving path or verdict), a CVSS that rises by
  :data:`CVSS_STEP` or more over the members' highest, an EPSS by :data:`EPSS_STEP` or more. A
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
  (:func:`closes_for_key`, :mod:`app.services.ctem_settled_devices`);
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
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import String, cast, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ctem_signal import HOLD_RULE_KEY

logger = logging.getLogger(__name__)

#: A CVSS rise at or past this step over the members' highest is a new fact.
CVSS_STEP = 1.0
#: An EPSS rise at or past this step over the members' highest is a new fact.
EPSS_STEP = 0.1
#: #6685: the rule a hold was decided on, kept in its decision: a hold without it is read again once.
HOLD_RULE = "devices"
#: The evidence keys a signal flags CISA KEV under (``ctem_scope_gate.KEV_EVIDENCE_KEYS``).
_KEV_KEYS: tuple[str, ...] = ("kev", "cisa_kev")
#: The trigger paths and verdicts that prove an exploitation (``ctem_scope_gate.PROVING_*``).
_PROVING_PATHS: frozenset[str] = frozenset({"proven_exploitable", "mitigation_regression"})
_PROVING_VERDICTS: frozenset[str] = frozenset({"exposed", "exploitable", "proven"})


def _dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def signal_facts(evidence: Any, decision: Any, trigger_path: Any = "", provider: Any = "") -> dict[str, Any]:
    """What one signal says that weighs on relevance: ``{kev, pir, proven, cvss, epss}`` (pure).

    KEV from the evidence flags or the gate's ``exploited_in_wild``; PIR from the evidence's PIR
    matches or floor; proven from a proving path or verdict; the scores from the signal's own facts
    (``ctem_cases_source.signal_own_facts``), else from the gate's score checks of any source.
    ``cvss_source`` and ``epss_source`` say who gave each score (#6438): *provider* (the signal's
    source) for a score of its evidence, else the source the gate recorded; ``""`` when unknown.
    """
    from app.services.ctem_cases_source import signal_own_facts
    from app.services.ctem_scope_gate import CVSS_EVIDENCE_KEYS, EPSS_EVIDENCE_KEYS, evidence_score

    ev, record = _dict(evidence), _dict(decision)
    reconcile = _dict(record.get("reconcile"))
    kev = any(
        ev.get(k) is True or (isinstance(ev.get(k), str) and ev[k].strip().lower() == "true") for k in _KEV_KEYS
    ) or (reconcile.get("exploited_in_wild") is True)
    pir = ev.get("pir_floor_met") is True or bool(ev.get("pir"))
    verdict = str(ev.get("verdict") or "").strip().lower()
    proven = str(trigger_path or "") in _PROVING_PATHS or verdict in _PROVING_VERDICTS
    own = signal_own_facts(ev, record)
    scores: dict[str, float | None] = {name: _number(own.get(name)) for name in ("cvss", "epss")}
    reporter = str(provider or "").strip().lower()
    sources: dict[str, str] = {}
    for name, keys in (("cvss", CVSS_EVIDENCE_KEYS), ("epss", EPSS_EVIDENCE_KEYS)):
        in_evidence = scores[name] is not None and evidence_score(ev, keys) == scores[name]
        sources[name] = reporter if in_evidence else str(own.get(f"{name}_source") or "")
    checks = record.get("policy_checks")
    for check in checks if isinstance(checks, list) else []:
        if not isinstance(check, dict):
            continue
        name = {"cvss_min": "cvss", "epss_min": "epss"}.get(str(check.get("rule") or ""))
        value = _number(check.get("value"))
        if name and scores[name] is None and value is not None:
            scores[name] = value
            source = str(check.get("source") or "").strip().lower()
            sources[name] = reporter if source == "evidence" else source
    return {
        "kev": kev,
        "pir": pir,
        "proven": proven,
        **scores,
        "cvss_source": sources["cvss"],
        "epss_source": sources["epss"],
    }


def _baseline(known: dict[str, Any], name: str, source: str) -> tuple[float | None, bool]:
    """``(baseline, comparable)`` of the score *name* read from *source* on a settled case (#6438, pure).

    The members' highest from the same source, else their highest from an unnamed source. Not
    comparable when every score they held names another source. Without a source on either side,
    the members' highest.
    """
    highest = _number(known.get(name))
    by_source = _dict(_dict(known.get("by_source")).get(name))
    if not source or not by_source:
        return highest, True
    same = _number(by_source.get(source, by_source.get("")))
    return same, same is not None


def new_score(known: dict[str, Any], name: str, value: float, source: str) -> str:
    """What the score *name* of *value* from *source* brings over *known*, ``""`` when nothing (pure)."""
    base, comparable = _baseline(known, name, source)
    if not comparable:
        return ""  # #6438: another source's figure for a flaw already weighed is no rise.
    if base is None:
        return f"{name.upper()} {value:g}, none recorded on the settled case"
    step = CVSS_STEP if name == "cvss" else EPSS_STEP
    return f"{name.upper()} {value:g}, up from {base:g}" if value - base >= step - 1e-9 else ""


def new_relevance_fact(signal: Any, known: dict[str, Any]) -> str:
    """What *signal* brings that the settled relevance verdict did not weigh, ``""`` when nothing; pure.

    *known* is :func:`member_facts` of the settled case: ``{kev, pir, cvss, epss, by_source}``, the
    scores the highest its members held (``None`` when none held one), by source in ``by_source``.
    """
    facts = signal_facts(
        getattr(signal, "evidence", None),
        getattr(signal, "decision", None),
        getattr(signal, "trigger_path", ""),
        getattr(signal, "source_provider", ""),
    )
    if facts["proven"]:
        return "exploitation proven"
    if facts["kev"] and not known.get("kev"):
        return "known exploited (KEV)"
    if facts["pir"] and not known.get("pir"):
        return "PIR match"
    for name in ("cvss", "epss"):
        value = facts[name]
        if value is not None and (why := new_score(known, name, value, facts[f"{name}_source"])):
            return why
    return ""


def settled_score(record: dict[str, Any] | None) -> tuple[bool, Any, Any]:
    """``(settled, score, bar)`` of a relevance record: settled when it says not relevant (pure)."""
    if not isinstance(record, dict):
        return False, None, None
    score, bar, verdict = record.get("score"), record.get("bar"), record.get("relevant")
    figure, floor = _number(score), _number(bar)
    if verdict is None and figure is not None and floor is not None:
        verdict = figure >= floor
    return verdict is False, score, bar


def _resolved_on(organization_id: uuid.UUID, vertical: str, wanted: Sequence[str]) -> Any:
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


async def settled_case_for_key(
    db: AsyncSession, organization_id: uuid.UUID, vertical: str, keys: tuple[str, ...]
) -> Any:
    """The newest resolved, non-demo case holding one of *keys*, when it resolved ``not_relevant``."""
    from app.services import ctem_cases as rules
    from app.services.ctem_case_loop import join_keys

    wanted = [k for k in dict.fromkeys(keys) if k]
    if not wanted:
        return None
    for case in (await db.execute(_resolved_on(organization_id, vertical, wanted).limit(5))).scalars():
        if any(k in wanted for k in join_keys(case)):
            return case if case.resolution_kind == rules.NOT_RELEVANT else None
    return None


async def closes_for_key(
    db: AsyncSession, organization_id: uuid.UUID, vertical: str, keys: tuple[str, ...], *, kind: str = ""
) -> list[Any]:
    """Every close of *keys* resolved *kind*, newest first, back to the last case resolved another way (#6685).

    *kind* is ``not_relevant`` when none is given.
    """
    from app.services import ctem_cases as rules
    from app.services.ctem_case_loop import join_keys

    wanted = [k for k in dict.fromkeys(keys) if k]
    out: list[Any] = []
    for case in (await db.execute(_resolved_on(organization_id, vertical, wanted))).scalars() if wanted else ():
        if not any(k in wanted for k in join_keys(case)):
            continue
        if case.resolution_kind != (kind or rules.NOT_RELEVANT):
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
    from app.services.ctem_case_loop import RELEVANCE_KIND, relevance_of
    from app.services.ctem_not_relevant_close import _settled_flag

    rows = list(
        (
            await db.execute(
                select(CtemCaseEvent)
                .where(CtemCaseEvent.case_id == case.id, CtemCaseEvent.kind == RELEVANCE_KIND)
                # #6450: its own first: a record a merge moved in carries the folded case in ``from_value``.
                .order_by(CtemCaseEvent.from_value.is_not(None), CtemCaseEvent.at.desc())
            )
        ).scalars()
    )
    record = relevance_of(getattr(rows[0], "evidence", None)) if rows else None
    if record is None:
        return None
    origin = getattr(rows[0], "from_value", None)
    same = [relevance_of(getattr(r, "evidence", None)) for r in rows[1:] if getattr(r, "from_value", None) == origin]
    flag = _settled_flag([r for r in reversed(same) if r], record)
    return record if flag is None else {**record, "below_bar_settled": flag}


def known_facts(rows: Iterable[tuple[Any, Any, Any, Any]]) -> dict[str, Any]:
    """What signals carried, each ``(evidence, decision, trigger path, provider)``, added up (:func:`add_up`, pure)."""
    return add_up(signal_facts(evidence, decision, path, provider) for evidence, decision, path, provider in rows)


def add_up(read: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    """Any KEV, any PIR match, the highest CVSS and EPSS of what :func:`signal_facts` *read* (pure).

    ``by_source`` holds the highest of each score per source, ``""`` for an unnamed one (#6438).
    """
    by_source: dict[str, dict[str, float]] = {"cvss": {}, "epss": {}}
    known: dict[str, Any] = {"kev": False, "pir": False, "cvss": None, "epss": None, "by_source": by_source}
    for facts in read:
        known["kev"] = known["kev"] or bool(facts.get("kev"))
        known["pir"] = known["pir"] or bool(facts.get("pir"))
        for name in ("cvss", "epss"):
            value = _number(facts.get(name))
            if value is None:
                continue
            if known[name] is None or value > known[name]:
                known[name] = value
            source = str(facts.get(f"{name}_source") or "")
            by_source[name][source] = max(value, by_source[name].get(source, value))
    return known


async def member_facts(db: AsyncSession, *cases: Any) -> dict[str, Any]:
    """What the members of *cases* carried (:func:`known_facts`)."""
    from app.models.ctem_signal import CtemSignal

    columns = (CtemSignal.evidence, CtemSignal.decision, CtemSignal.trigger_path, CtemSignal.source_provider)
    rows = [row for c in cases for row in (await db.execute(select(*columns).where(CtemSignal.case_id == c.id))).all()]
    return known_facts((evidence, decision, path, provider) for evidence, decision, path, provider in rows)


async def member_cves(db: AsyncSession, case: Any) -> set[str]:
    """Every CVE id the members of *case* name, upper case (#6438)."""
    from app.models.ctem_signal import CtemSignal
    from app.services.ctem_case_loop import signal_cves

    rows = (
        await db.execute(
            select(CtemSignal.evidence, CtemSignal.subject_ref, CtemSignal.subject_label).where(
                CtemSignal.case_id == case.id
            )
        )
    ).all()
    return {cve for row in rows for cve in signal_cves(row)}


def several_cves(signal: Any, keys: tuple[str, ...]) -> list[str]:
    """The CVEs of a device signal naming several, whose key names its device or their fix, else ``[]`` (#6438, pure)."""
    from app.services import ctem_case_loop as loop

    if getattr(signal, "subject_kind", None) != "asset" or not keys:
        return []
    if not keys[0].startswith((loop.DEVICE_KEY_PREFIX, loop.FIX_KEY_PREFIX)):
        return []
    cves = loop.signal_cves(signal)
    return cves if len(cves) > 1 else []


@dataclass(frozen=True)
class SettledKey:
    """A case closed not relevant that answers for *keys*; *cve* when only its members naming that CVE count."""

    case: Any
    keys: tuple[str, ...]
    cve: str = ""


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
    compared, so nothing is decided.
    """

    held: tuple[Held, ...] = ()
    why: str = ""
    new_device: bool = False
    unread: bool = False
    known_exploited: bool = False


async def settled_cases(db: AsyncSession, signal: Any, *, vertical: str, keys: tuple[str, ...]) -> list[SettledKey]:
    """The cases that closed what *signal* names not relevant; ``[]`` when any of it is not closed that way.

    One case, found on *keys*, but for a device signal naming several CVEs (:func:`several_cves`): then
    every CVE needs its own (#6438). A CVE is settled by the newest resolved case of its CVE key, else by
    the settled case of the signal's own key when a member of that case names the CVE. A CVE an open case
    works is not settled.
    """
    from app.services import ctem_case_loop as loop

    organization_id = signal.organization_id
    cves = several_cves(signal, keys)
    if not cves:
        case = await settled_case_for_key(db, organization_id, vertical, keys)
        return [] if case is None else [SettledKey(case, keys)]
    worked = {
        loop.canonical_key(key)
        for case in await loop._open_cases(db, organization_id, vertical)
        for key in loop.join_keys(case)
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
    closes = await closes_for_key(db, signal.organization_id, vertical, found.keys)
    return [found.case, *(c for c in closes if c.id != found.case.id)]


async def _uncovered(db: AsyncSession, signal: Any, closes: Sequence[Any], cve: str) -> tuple[str, ...] | None:
    """The devices of *signal* no close of *closes* covered; ``None`` when the inventory cannot be read.

    A signal that names no device is covered only by a member about the same subject that named none either; its
    subject is answered otherwise.
    """
    from app.services.ctem_decided_hold import subject_of
    from app.services.ctem_decision_devices import case_members
    from app.services.ctem_settled_devices import devices_outside, named_devices

    by_case = await case_members(db, closes)
    members = [(m.about, m.devices) for held in by_case.values() for m in held if not cve or cve in m.cves]
    devices = named_devices(signal.subject_kind, signal.subject_ref, signal.evidence, signal.decision)
    if devices.names:
        return await devices_outside(db, signal.organization_id, devices, [named for _, named in members])
    subject = subject_of(signal.subject_kind, signal.subject_ref)
    return () if any(about == subject and not named.names for about, named in members) else (subject[1] or "?",)


async def read_hold(db: AsyncSession, signal: Any, *, vertical: str, keys: tuple[str, ...]) -> HoldReading:
    """Whether the cases of :func:`settled_cases` hold *signal*; writes nothing.

    Every case must say not relevant and meet no new fact. The devices are compared last, and only when they decide.
    """
    from app.services.ctem_settled_devices import affected_names

    read: list[tuple[SettledKey, Held, list[Any]]] = []
    exploited = signal_facts(signal.evidence, signal.decision, signal.trigger_path, signal.source_provider)["kev"]
    for found in await settled_cases(db, signal, vertical=vertical, keys=keys):
        record = await settled_record(db, found.case)
        below, score, bar = settled_score(record)
        if not below:
            return HoldReading()
        settled = (record or {}).get("below_bar_settled") is not False
        closes = [found.case] if settled else await _closes(db, signal, vertical, found)
        known = await member_facts(db, *closes)
        why = new_relevance_fact(signal, known)
        if why:
            return HoldReading(why=why)
        exploited = exploited or known["kev"]
        read.append((found, Held(found.case, settled, score, bar), closes))
    proven = affected_names(signal) if exploited else frozenset()
    unread = False
    for found, held, closes in read:
        if held.settled and not proven:
            continue
        covering = await _closes(db, signal, vertical, found) if held.settled else closes
        outside = await _uncovered(db, signal, covering, found.cve)
        if outside is None:
            unread = True
        elif held.settled and proven.intersection(outside):
            return HoldReading(why="an affected version proven on a device no close covered", new_device=True)
        elif not held.settled and outside:
            return HoldReading(why="a device no close covered, the score not settled", new_device=True)
    return HoldReading(tuple(held for _, held, _ in read), unread=unread, known_exploited=exploited)


def write_hold(signal: Any, reading: HoldReading, now: datetime) -> None:
    """Put *signal* on the watchlist with the reason *reading* gives, true for each case that holds it (#6685)."""
    from app.services import ctem_case_loop as loop

    settled = [h for h in reading.held if h.settled]
    covered = [h for h in reading.held if not h.settled]

    def names(held: Iterable[Held]) -> str:
        return ", ".join(dict.fromkeys(str(h.case.id) for h in held))

    if not covered:
        code = loop.SETTLED_NOT_RELEVANT_CODE
        reason = f"settled below the relevance bar on resolved case {names(settled)}, no new fact"
    elif not settled:
        code = loop.NOT_RELEVANT_SAME_DEVICES_CODE
        reason = f"the devices resolved case {names(covered)} closed as not relevant, no new fact"
    else:
        code = loop.NOT_RELEVANT_SEVERAL_CODE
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
        "cvss_step": CVSS_STEP,
        "epss_step": EPSS_STEP,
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
        "reason": reason[: loop.COLUMN_MAX],
        "reason_code": code,
        "reason_params": params,
        HOLD_RULE_KEY: HOLD_RULE,
    }
    signal.updated_at = now


async def hold_on_settled(db: AsyncSession, signal: Any, *, vertical: str, keys: tuple[str, ...], now: datetime) -> Any:
    """Keep a signal with no new fact off a new case on a key closed not relevant; the case, else ``None``.

    Each case of :func:`read_hold` records the signal. When the devices could not be compared, the case is
    answered and the signal left confirmed with no case, so the next sweep decides it (#6685). The caller holds the
    key lock and commits.
    """
    from app.services import ctem_case_loop as loop
    from app.services.ctem.core.system_actor import SYSTEM_ACTOR
    from app.services.ctem.signals.case_link import SIGNAL_HELD_CLOSED, SIGNAL_SOURCE

    reading = await read_hold(db, signal, vertical=vertical, keys=keys)
    if not reading.held:
        if reading.why:
            logger.info("CTEM #5902: signal %s opens past its not relevant close (%s)", signal.id, reading.why)
        return None
    first = reading.held[0].case
    if reading.unread:
        logger.info("CTEM #6685: signal %s waits, its devices not compared with case %s", signal.id, first.id)
        return first
    write_hold(signal, reading, now)
    for held in {h.case.id: h for h in reading.held}.values():
        why = "settled below the relevance bar" if held.settled else "closed as not relevant on the same devices"
        db.add(
            loop._event(
                held.case.id,
                SYSTEM_ACTOR,
                "signal",
                now,
                issue=f"{SIGNAL_SOURCE}:{signal.id}",
                to_value=SIGNAL_HELD_CLOSED,
                reason=f"{why}, no new fact: case kept resolved (#5902)",
            )
        )
    return first


__all__ = [
    "CVSS_STEP",
    "EPSS_STEP",
    "HOLD_RULE",
    "Held",
    "HoldReading",
    "add_up",
    "closes_for_key",
    "hold_on_settled",
    "known_facts",
    "member_cves",
    "member_facts",
    "new_relevance_fact",
    "new_score",
    "read_hold",
    "settled_case_for_key",
    "settled_cases",
    "settled_record",
    "settled_score",
    "several_cves",
    "signal_facts",
    "write_hold",
]
