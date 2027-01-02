# SPDX-License-Identifier: Apache-2.0

"""Whether a signal carries a fact its settled decision did not have."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

from app.models.ctem_signal import FLAW_HOLD_RULE
from app.services.ctem.core import evidence_scores
from app.services.ctem.risks import signal_facts as ctem_signal_facts

#: A CVSS rise at or past this step over the members' highest is a new fact.
CVSS_STEP = 1.0


#: An EPSS rise at or past this step over the members' highest is a new fact.
EPSS_STEP = 0.1


#: #6685: the rule a hold was decided on, kept in its decision: a hold without it is read again once.
HOLD_RULE = "devices"


def hold_rule(signal: Any) -> str:
    """The rule a hold of *signal* on a closed case is decided on: a code finding is also held by its flaw (#7583, pure)."""
    return FLAW_HOLD_RULE if str(getattr(signal, "subject_kind", None) or "") == "code" else HOLD_RULE


#: The trigger paths and verdicts that prove an exploitation (``ctem_scope_gate.PROVING_*``).
_PROVING_PATHS: frozenset[str] = frozenset({"proven_exploitable", "mitigation_regression"})


_PROVING_VERDICTS: frozenset[str] = frozenset({"exposed", "exploitable", "proven"})


def _dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def signal_facts(evidence: Any, decision: Any, trigger_path: Any = "", provider: Any = "") -> dict[str, Any]:
    """What one signal says that weighs on relevance: ``{kev, pir, proven, cvss, epss}`` (pure).

    KEV from the evidence flags or the gate's ``exploited_in_wild``; PIR from the evidence's PIR
    matches or floor; proven from a proving path or verdict; the scores from the signal's own facts
    (``signal_facts.signal_own_facts``), else from the gate's score checks of any source.
    ``cvss_source`` and ``epss_source`` say who gave each score (#6438): *provider* (the signal's
    source) for a score of its evidence, else the source the gate recorded; ``""`` when unknown.
    """
    ev, record = _dict(evidence), _dict(decision)
    reconcile = _dict(record.get("reconcile"))
    kev = evidence_scores.known_exploited(ev) or reconcile.get("exploited_in_wild") is True
    pir = ev.get("pir_floor_met") is True or bool(ev.get("pir"))
    verdict = str(ev.get("verdict") or "").strip().lower()
    proven = str(trigger_path or "") in _PROVING_PATHS or verdict in _PROVING_VERDICTS
    own = ctem_signal_facts.signal_own_facts(ev, record)
    scores: dict[str, float | None] = {name: number(own.get(name)) for name in ("cvss", "epss")}
    reporter = str(provider or "").strip().lower()
    sources: dict[str, str] = {}
    for name, keys in (("cvss", evidence_scores.CVSS_KEYS), ("epss", evidence_scores.EPSS_KEYS)):
        in_evidence = scores[name] is not None and evidence_scores.score(ev, keys) == scores[name]
        sources[name] = reporter if in_evidence else str(own.get(f"{name}_source") or "")
    checks = record.get("policy_checks")
    for check in checks if isinstance(checks, list) else []:
        if not isinstance(check, dict):
            continue
        name = {"cvss_min": "cvss", "epss_min": "epss"}.get(str(check.get("rule") or ""))
        value = number(check.get("value"))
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
    highest = number(known.get(name))
    by_source = _dict(_dict(known.get("by_source")).get(name))
    if not source or not by_source:
        return highest, True
    same = number(by_source.get(source, by_source.get("")))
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
            value = number(facts.get(name))
            if value is None:
                continue
            if known[name] is None or value > known[name]:
                known[name] = value
            source = str(facts.get(f"{name}_source") or "")
            by_source[name][source] = max(value, by_source[name].get(source, value))
    return known
