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
  record (an exposure proof, a person's dismissal) is not settled by relevance and opens as before;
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
- :func:`hold_on_settled`: no new fact, so no case and no gate: the signal goes to the watchlist
  with the reason code ``settled_not_relevant`` and each settled case records it in its history
  (a ``signal`` event, no state change, no member added). Active or passive does not matter: the
  verdict is about relevance, not exposure. A later signal is decided again.

The caller commits.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Iterable
from datetime import datetime
from typing import Any

from sqlalchemy import String, cast, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

#: A CVSS rise at or past this step over the members' highest is a new fact.
CVSS_STEP = 1.0
#: An EPSS rise at or past this step over the members' highest is a new fact.
EPSS_STEP = 0.1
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
    for name, step in (("cvss", CVSS_STEP), ("epss", EPSS_STEP)):
        value = facts[name]
        if value is None:
            continue
        base, comparable = _baseline(known, name, facts[f"{name}_source"])
        if not comparable:
            continue  # #6438: another source's figure for a flaw already weighed is no rise.
        if base is None:
            return f"{name.upper()} {value:g}, none recorded on the settled case"
        if value - base >= step - 1e-9:
            return f"{name.upper()} {value:g}, up from {base:g}"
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


async def settled_case_for_key(
    db: AsyncSession, organization_id: uuid.UUID, vertical: str, keys: tuple[str, ...]
) -> Any:
    """The newest resolved, non-demo case holding one of *keys*, when it resolved ``not_relevant``."""
    from app.models.ctem_case import CtemCase
    from app.services import ctem_cases as rules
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
            return case if case.resolution_kind == rules.NOT_RELEVANT else None
    return None


async def settled_record(db: AsyncSession, case: Any) -> dict[str, Any] | None:
    """The newest relevance record of *case*, ``None`` when it has none or it is unreadable."""
    from app.models.ctem_case import CtemCaseEvent
    from app.services.ctem_case_loop import RELEVANCE_KIND, relevance_of

    rows = (
        await db.execute(
            select(CtemCaseEvent)
            .where(CtemCaseEvent.case_id == case.id, CtemCaseEvent.kind == RELEVANCE_KIND)
            # #6450: its own first: a record a merge moved in carries the folded case in ``from_value``.
            .order_by(CtemCaseEvent.from_value.is_not(None), CtemCaseEvent.at.desc())
            .limit(1)
        )
    ).scalars()
    for row in rows:
        return relevance_of(getattr(row, "evidence", None))
    return None


def known_facts(rows: Iterable[tuple[Any, Any, Any, Any]]) -> dict[str, Any]:
    """What signals carried, each ``(evidence, decision, trigger path, provider)``: any KEV, any PIR match, the
    highest CVSS and EPSS (pure).

    ``by_source`` holds the highest of each score per source, ``""`` for an unnamed one (#6438).
    """
    by_source: dict[str, dict[str, float]] = {"cvss": {}, "epss": {}}
    known: dict[str, Any] = {"kev": False, "pir": False, "cvss": None, "epss": None, "by_source": by_source}
    for evidence, decision, path, provider in rows:
        facts = signal_facts(evidence, decision, path, provider)
        known["kev"] = known["kev"] or facts["kev"]
        known["pir"] = known["pir"] or facts["pir"]
        for name in ("cvss", "epss"):
            value = facts[name]
            if value is None:
                continue
            if known[name] is None or value > known[name]:
                known[name] = value
            source = facts[f"{name}_source"]
            by_source[name][source] = max(value, by_source[name].get(source, value))
    return known


async def member_facts(db: AsyncSession, case: Any) -> dict[str, Any]:
    """What the members of *case* carried (:func:`known_facts`)."""
    from app.models.ctem_signal import CtemSignal

    rows = (
        await db.execute(
            select(CtemSignal.evidence, CtemSignal.decision, CtemSignal.trigger_path, CtemSignal.source_provider).where(
                CtemSignal.case_id == case.id
            )
        )
    ).all()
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


async def settled_cases(db: AsyncSession, signal: Any, *, vertical: str, keys: tuple[str, ...]) -> list[Any]:
    """The cases that settled what *signal* names not relevant, each once; ``[]`` when any of it is unsettled.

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
        return [] if case is None else [case]
    worked = {
        loop.canonical_key(key)
        for case in await loop._open_cases(db, organization_id, vertical)
        for key in loop.join_keys(case)
    }
    found: dict[Any, Any] = {}
    for cve in cves:
        key = f"patch:vulnerability/{cve.lower()}"
        if key in worked:
            return []
        case = await settled_case_for_key(db, organization_id, vertical, (key,))
        if case is None:
            # The CVE key is read too, so a newer case that closed this CVE another way leaves it unsettled.
            case = await settled_case_for_key(db, organization_id, vertical, (key, *keys))
            if case is None or cve not in await member_cves(db, case):
                return []
        found[case.id] = case
    return list(found.values())


async def hold_on_settled(db: AsyncSession, signal: Any, *, vertical: str, keys: tuple[str, ...], now: datetime) -> Any:
    """Keep a signal with no new fact off a new case on a key settled not relevant; the case, else ``None``.

    Held only when every case of :func:`settled_cases` is settled by its record and none meets a new fact;
    each records the signal, and the decision names the first one's figures. The caller holds the key lock
    and commits.
    """
    from app.services import ctem_case_loop as loop
    from app.services import ctem_cases as rules

    cases = await settled_cases(db, signal, vertical=vertical, keys=keys)
    if not cases:
        return None
    figures: list[tuple[Any, Any]] = []
    for held in cases:
        settled, held_score, held_bar = settled_score(await settled_record(db, held))
        if not settled:
            return None
        why = new_relevance_fact(signal, await member_facts(db, held))
        if why:
            logger.info("CTEM #5902: signal %s opens past settled case %s (%s)", signal.id, held.id, why)
            return None
        figures.append((held_score, held_bar))
    case, (score, bar) = cases[0], figures[0]
    names = ", ".join(str(held.id) for held in cases)
    closed = getattr(case, "state_since", None)
    decision = signal.decision if isinstance(signal.decision, dict) else {}
    signal.state = "watchlist"
    signal.decision = {
        **decision,
        "outcome": "watchlist",
        "state": "watchlist",
        "reason": f"settled below the relevance bar on resolved case {names}, no new fact"[: loop.COLUMN_MAX],
        "reason_code": loop.SETTLED_NOT_RELEVANT_CODE,
        "reason_params": {
            "case_id": str(case.id),
            "score": score,
            "bar": bar,
            "resolved": closed.date().isoformat() if isinstance(closed, datetime) else "",
            # The steps the next step sentence states, so the words follow the rule (#5926 UX r1 B2).
            "cvss_step": CVSS_STEP,
            "epss_step": EPSS_STEP,
        },
    }
    signal.updated_at = now
    for held in cases:
        db.add(
            loop._event(
                held.id,
                rules.SYSTEM_ACTOR,
                "signal",
                now,
                issue=f"{loop.SIGNAL_SOURCE}:{signal.id}",
                to_value=rules.SIGNAL_HELD_CLOSED,
                reason="settled below the relevance bar, no new fact: case kept resolved (#5902)",
            )
        )
    return case


__all__ = [
    "CVSS_STEP",
    "EPSS_STEP",
    "hold_on_settled",
    "known_facts",
    "member_cves",
    "member_facts",
    "new_relevance_fact",
    "settled_case_for_key",
    "settled_cases",
    "settled_record",
    "settled_score",
    "several_cves",
    "signal_facts",
]
