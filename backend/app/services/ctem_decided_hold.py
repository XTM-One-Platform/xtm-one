# SPDX-License-Identifier: Apache-2.0

"""#5961: a fix key a person closed by decision never reopens a case on a member's signal with no new fact.

A patch case resolved ``closed_by_decision`` records a person's answer about the remediation ("do not
fix: library copies only"), for the devices or subjects its members name. Per-device vulnerability
signals from an active source (Defender) keep arriving after that close with the same facts. The
#5618 hold reads passive sightings only, so before #5961 each such signal opened a new case on the
same key, with a full loop run, and the person was asked again. The rule, read under the key lock by
:func:`app.services.ctem_case_loop.open_from_signal` when no open case holds the key and the #5618
and #5902 holds did not apply:

- :func:`decided_case_for_key`: the newest resolved case of the key, when its resolution is
  ``closed_by_decision`` (a newer case resolved another way leaves the key undecided);
- :func:`decided_members`: what the decided case's members carried: their subjects, the facts
  :func:`app.services.ctem_settled_relevance.member_facts` reads, and their fixed versions;
- :func:`new_decision_fact`: whether the signal brings what the decision did not weigh: a subject
  that is not a member of the decided case, a fact
  :func:`app.services.ctem_settled_relevance.new_relevance_fact` counts (KEV, PIR, proof of
  exploitation, a CVSS or EPSS rise), or a fixed version none of the members recorded (pure);
- :func:`hold_on_decided`: nothing new, so no case and no gate: the signal goes to the watchlist with
  the reason code ``decided_no_new_fact`` and the decided case records it in its history (a
  ``signal`` event, no state change, no member added). Active or passive does not matter: the
  decision is about the remediation, not about exposure. A later signal is decided again.

The caller commits.
"""

from __future__ import annotations

import logging
import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import String, cast, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

#: The resolution of a case a person closed by decision (``ctem_resolved_sighting.HOLDING_RESOLUTIONS``).
CLOSED_BY_DECISION = "closed_by_decision"
#: The note the decided case's history gets for each held signal.
SIGHTING_NOTE = "signal on a member of a case closed by decision, no new fact: case kept resolved (#5961)"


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

    *members* is :func:`decided_members` of the decided case: ``{subjects, facts, fixed_versions}``.
    *weigh_fixed_version* off (#6407, a risk accepted with the fix known) leaves the fixed version out:
    only the subject and the relevance facts count.
    """
    from app.services.ctem_settled_relevance import new_relevance_fact

    subject = subject_of(getattr(signal, "subject_kind", None), getattr(signal, "subject_ref", None))
    if not subject[1] or subject not in members.get("subjects", set()):
        return "not a member of the decided case"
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
    """The subjects, facts and fixed versions the members of *case* carried."""
    from app.models.ctem_signal import CtemSignal
    from app.services.ctem_settled_relevance import signal_facts

    subjects: set[tuple[str, str]] = set()
    versions: set[str] = set()
    known: dict[str, Any] = {"kev": False, "pir": False, "cvss": None, "epss": None}
    rows = (
        await db.execute(
            select(
                CtemSignal.subject_kind,
                CtemSignal.subject_ref,
                CtemSignal.evidence,
                CtemSignal.decision,
                CtemSignal.trigger_path,
            ).where(CtemSignal.case_id == case.id)
        )
    ).all()
    for kind, ref, evidence, decision, path in rows:
        subject = subject_of(kind, ref)
        if subject[1]:
            subjects.add(subject)
        version = fixed_version_of(evidence)
        if version:
            versions.add(version)
        facts = signal_facts(evidence, decision, path)
        known["kev"] = known["kev"] or facts["kev"]
        known["pir"] = known["pir"] or facts["pir"]
        for name in ("cvss", "epss"):
            value = facts[name]
            if value is not None and (known[name] is None or value > known[name]):
                known[name] = value
    return {"subjects": subjects, "facts": known, "fixed_versions": versions}


async def hold_on_decided(db: AsyncSession, signal: Any, *, vertical: str, keys: tuple[str, ...], now: datetime) -> Any:
    """Keep a member's signal with no new fact off a new case on a key closed by decision; the case, else ``None``.

    The caller holds the key lock and commits.
    """
    from app.services import ctem_case_loop as loop
    from app.services import ctem_cases as rules
    from app.services.ctem_settled_relevance import CVSS_STEP, EPSS_STEP

    case = await decided_case_for_key(db, signal.organization_id, vertical, keys)
    if case is None:
        return None
    why = new_decision_fact(signal, await decided_members(db, case))
    if why:
        logger.info("CTEM #5961: signal %s opens past decided case %s (%s)", signal.id, case.id, why)
        return None
    closed = getattr(case, "state_since", None)
    decision = signal.decision if isinstance(signal.decision, dict) else {}
    signal.state = "watchlist"
    signal.decision = {
        **decision,
        "outcome": "watchlist",
        "state": "watchlist",
        "reason": f"closed by decision on resolved case {case.id}, no new fact"[: loop.COLUMN_MAX],
        "reason_code": loop.DECIDED_NO_NEW_FACT_CODE,
        "reason_params": {
            "case_id": str(case.id),
            "resolved": closed.date().isoformat() if isinstance(closed, datetime) else "",
            "cvss_step": CVSS_STEP,
            "epss_step": EPSS_STEP,
        },
    }
    signal.updated_at = now
    db.add(
        loop._event(
            case.id,
            rules.SYSTEM_ACTOR,
            "signal",
            now,
            issue=f"{loop.SIGNAL_SOURCE}:{signal.id}",
            to_value=rules.SIGNAL_HELD_CLOSED,
            reason=SIGHTING_NOTE,
        )
    )
    return case


__all__ = [
    "CLOSED_BY_DECISION",
    "SIGHTING_NOTE",
    "decided_case_for_key",
    "decided_members",
    "fixed_version_of",
    "hold_on_decided",
    "new_decision_fact",
    "subject_of",
]
