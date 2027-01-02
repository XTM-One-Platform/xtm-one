# SPDX-License-Identifier: Apache-2.0

"""Whether a signal joining a case brings a fact its members did not carry (#7328).

A decision waiting on a person is outdated by a new fact, never by the same finding reported again. New is: a finding
on a device or in a place no member names it on, an affected version, a fix, a severity, a score rise
(:mod:`app.services.ctem.risks.new_facts`), a proof, a KEV or PIR match, an exposed service, or an active read of what
was only seen passively. Doubt is a new fact: a case whose members cannot be read flags its decisions.
"""

from __future__ import annotations

import logging
from collections.abc import Collection, Iterable
from typing import Any

from sqlalchemy import select

from app.services.ctem.assets import settled_devices, signal_facts
from app.services.ctem.core.folded_text import fold
from app.services.ctem.risks import advisory_names, decision_subject, new_facts
from app.services.ctem.risks import signal_facts as own_facts
from app.services.ctem.scoping import advisory_members, exposed_service, surface_source

logger = logging.getLogger(__name__)

#: The evidence keys that say where a finding sits, beside its device.
_PLACE_KEYS: tuple[str, ...] = (
    "affected_package",
    "affected_file",
    "code_repo_name",
    "container_repo_name",
    "repository",
    advisory_members.SOURCE_ENTRY_EVIDENCE,
)


def _findings(signal: Any) -> dict[tuple[Any, ...], set[str]]:
    """Per place (subject, repository entry, running version, device) of *signal*, the advisories it reports (pure)."""
    evidence = signal.evidence if isinstance(signal.evidence, dict) else {}
    devices = settled_devices.named_devices(signal.subject_kind, signal.subject_ref, evidence, signal.decision)
    given = {fold(str(name)) for name in (*devices.names, *devices.addresses, *devices.ids)} - {""}
    place = (
        decision_subject.subject_of(signal.subject_kind, signal.subject_ref),
        tuple(fold(str(evidence.get(key) or "")) for key in _PLACE_KEYS),
        signal_facts.signal_running_version(evidence) or "",
    )
    named = advisory_names.advisory_ids(signal)
    return {(*place, device): set(named) for device in (given or {""})}


def _said(signal: Any) -> set[tuple[str, ...]]:
    """What *signal* says of the finding itself: path, verdict, severity, fixes, exposed services (pure)."""
    evidence = signal.evidence if isinstance(signal.evidence, dict) else {}
    said = {
        ("path", str(signal.trigger_path or "")),
        ("verdict", str(evidence.get("verdict") or "").strip().lower()),
        ("severity", str(own_facts.signal_own_facts(evidence, signal.decision).get("advisory_severity") or "")),
        ("fix", decision_subject.fixed_version_of(evidence)),
        *(("fix", fold(f["product"]), f["fixed_version"]) for f in signal_facts.signal_fixes_of(evidence)),
        *(("exposure", fold(str(entry))) for entry in exposed_service.exposure_of(evidence)),
    }
    return {fact for fact in said if fact[-1]}


def _weight(signal: Any) -> dict[str, Any]:
    return new_facts.signal_facts(signal.evidence, signal.decision, signal.trigger_path, signal.source_provider)


class Known:
    """What the *members* of a case already say, read once and compared with many signals (pure)."""

    def __init__(self, members: Iterable[Any]) -> None:
        held = list(members)
        self._empty = not held
        self._places: dict[tuple[Any, ...], set[str]] = {}
        self._said: set[tuple[str, ...]] = set()
        for member in held:
            for place, advisories in _findings(member).items():
                self._places.setdefault(place, set()).update(advisories)
            self._said |= _said(member)
        self._all_passive = all(surface_source.is_passive(m) for m in held)
        weights = [_weight(m) for m in held]
        self._proven = any(w["proven"] for w in weights)
        self._weights = new_facts.add_up(weights) if weights else {}

    def new_fact(self, signal: Any) -> str:
        """What *signal* brings that none of the members carried, ``""`` when nothing."""
        if self._empty:
            return "first signal"
        for place, advisories in _findings(signal).items():
            if place not in self._places or not advisories <= self._places[place]:
                return "finding, device or version"
        if added := _said(signal) - self._said:
            return sorted(added)[0][0]
        if self._all_passive and not surface_source.is_passive(signal):
            return "active read"
        facts, before = _weight(signal), self._weights
        if facts["proven"] and not self._proven:
            return "exploitation proven"
        for name in ("kev", "pir"):
            if facts[name] and not before[name]:
                return name
        for name in ("cvss", "epss"):
            value = facts[name]
            if value is not None and (why := new_facts.new_score(before, name, value, facts[f"{name}_source"])):
                return why
        return ""


def new_fact(signal: Any, members: Iterable[Any]) -> str:
    """What *signal* brings that none of *members* carried, ``""`` when nothing; pure."""
    return Known(members).new_fact(signal)


def fact_columns() -> tuple[Any, ...]:
    """The signal columns the comparison reads."""
    from app.models.ctem_signal import CtemSignal

    return (
        CtemSignal.id,
        CtemSignal.evidence,
        CtemSignal.decision,
        CtemSignal.trigger_path,
        CtemSignal.source_provider,
        CtemSignal.subject_kind,
        CtemSignal.subject_ref,
        CtemSignal.subject_label,
    )


async def brings_new_fact(db: Any, signal: Any, case: Any, *, beside: Collection[str] = ()) -> bool:
    """Whether *signal* brings *case* a fact its other members, those of *beside* left out, did not carry.

    True when the members cannot be read. The read runs in a savepoint: a failure rolls back only itself.
    """
    from app.models.ctem_signal import CtemSignal

    try:
        async with db.begin_nested():
            query = select(*fact_columns()).where(CtemSignal.case_id == case.id, CtemSignal.id != signal.id)
            rows = (await db.execute(query.limit(advisory_members.MEMBER_SCAN_LIMIT))).all()
        why = new_fact(signal, [row for row in rows if str(row.id) not in beside])
    except Exception:
        logger.warning("CTEM case %s: members unreadable at a join, read as a new fact", case.id, exc_info=True)
        return True
    if not why:
        logger.info("CTEM case %s: signal %s repeats a member, its decisions stand", case.id, signal.id)
    return bool(why)
