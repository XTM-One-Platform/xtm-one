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
from app.services.ctem.risks import decision_subject, new_facts
from app.services.ctem.risks import signal_facts as own_facts
from app.services.ctem.scoping import advisory_members, exposed_service, resolved_sighting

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
    named = {fold(str(name)) for name in (*devices.names, *devices.addresses, *devices.ids)} - {""}
    place = (
        decision_subject.subject_of(signal.subject_kind, signal.subject_ref),
        tuple(fold(str(evidence.get(key) or "")) for key in _PLACE_KEYS),
        signal_facts.signal_running_version(evidence) or "",
    )
    advisories = advisory_members.advisory_ids(signal)
    return {(*place, device): set(advisories) for device in (named or {""})}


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


def new_fact(signal: Any, members: Iterable[Any]) -> str:
    """What *signal* brings that none of *members* carried, ``""`` when nothing; pure."""
    held = list(members)
    if not held:
        return "first signal"
    known: dict[tuple[Any, ...], set[str]] = {}
    said: set[tuple[str, ...]] = set()
    for member in held:
        for place, advisories in _findings(member).items():
            known.setdefault(place, set()).update(advisories)
        said |= _said(member)
    for place, advisories in _findings(signal).items():
        if place not in known or not advisories <= known[place]:
            return "finding, device or version"
    if added := _said(signal) - said:
        return sorted(added)[0][0]
    if not resolved_sighting.is_passive(signal) and all(resolved_sighting.is_passive(m) for m in held):
        return "active read"
    weights = [_weight(m) for m in held]
    facts, before = _weight(signal), new_facts.add_up(weights)
    if facts["proven"] and not any(w["proven"] for w in weights):
        return "exploitation proven"
    for name in ("kev", "pir"):
        if facts[name] and not before[name]:
            return name
    for name in ("cvss", "epss"):
        value = facts[name]
        if value is not None and (why := new_facts.new_score(before, name, value, facts[f"{name}_source"])):
            return why
    return ""


async def brings_new_fact(db: Any, signal: Any, case: Any, *, beside: Collection[str] = ()) -> bool:
    """Whether *signal* brings *case* a fact its other members, those of *beside* left out, did not carry.

    True when the members cannot be read. The read runs in a savepoint: a failure rolls back only itself.
    """
    from app.models.ctem_signal import CtemSignal

    columns = (
        CtemSignal.id,
        CtemSignal.evidence,
        CtemSignal.decision,
        CtemSignal.trigger_path,
        CtemSignal.source_provider,
        CtemSignal.subject_kind,
        CtemSignal.subject_ref,
        CtemSignal.subject_label,
    )
    try:
        async with db.begin_nested():
            query = select(*columns).where(CtemSignal.case_id == case.id, CtemSignal.id != signal.id)
            rows = (await db.execute(query.limit(advisory_members.MEMBER_SCAN_LIMIT))).all()
        why = new_fact(signal, [row for row in rows if str(row.id) not in beside])
    except Exception:
        logger.warning("CTEM case %s: members unreadable at a join, read as a new fact", case.id, exc_info=True)
        return True
    if not why:
        logger.info("CTEM case %s: signal %s repeats a member, its decisions stand", case.id, signal.id)
    return bool(why)
