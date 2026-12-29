# SPDX-License-Identifier: Apache-2.0

"""#6728: a member of a closed case keeps the devices it was closed with; a new device gets a signal of its own.

A signal keyed by its subject (a CVE) is updated in place by a later sighting, which replaces the devices it names.
On a member of a closed case that hid the new device behind the decision, and took from the case the device it had
decided. :func:`place` reads each such sighting, called by :func:`app.services.ctem_signals.record_signal`:

- every device is one the case held, whatever name it goes by: the member is updated, its devices kept as they were;
- a device is new: the sighting is recorded under a key of its own (:func:`own_key`), naming only the devices the case
  did not hold, and the gate decides that signal as any other. The member is not touched. The next sighting of the
  same device meets the same signal, so a source that alternates between two devices opens one case, once;
- the inventory cannot be read: nothing is decided. The member keeps the new names beside its own, and
  :func:`settle`, run by the pass of :mod:`app.services.ctem_settled_recheck`, reads the sighting again.

The inventory is read only for a name not compared before: the ``covered_devices`` event of the case keeps what each
name was found to be (``same``, ``apart``). Its ``to_value`` is empty while a comparison is owed, so :func:`settle`
also takes the members a sighting had changed before this rule.

Only a decision about a flaw or its fix is read (``compares_devices``), and only when the flaw or the software is the
subject of the signal: one whose subject is the device itself never changes device. The member of an open case follows
:mod:`app.services.ctem_open_devices` (#6739). The caller commits.
"""

from __future__ import annotations

import json
import logging
import uuid
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from datetime import datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import String, cast, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ctem_case import COVERED_WAITING_WHERE, OPEN_STATES, CtemCase, CtemCaseEvent
from app.models.ctem_signal import CtemSignal
from app.services.ctem.signals.case_link import COVERED_KIND
from app.services.ctem_decision_devices import (
    COMPARED,
    Decision,
    case_members,
    compares_devices,
    covered_record,
    member_of,
    members_about,
    recorded_member,
)
from app.services.ctem_settled_devices import Devices, devices_covered, named_devices

if TYPE_CHECKING:
    from app.services.ctem_signals import SignalInput

logger = logging.getLogger(__name__)

#: The subjects that are not the device: a later sighting of one may name another device.
_SUBJECTS: frozenset[str] = frozenset({"vulnerability", "software"})
#: The evidence keys naming the devices of a signal.
_NAME_KEYS: tuple[str, ...] = ("assets", "asset", "hostnames", "hosts")
_DEVICE_KEYS: tuple[str, ...] = (*_NAME_KEYS, "urls", "ips")
#: A code repository's identity key (``inventory.connectors.code.repository_key``), stable across renames.
_REPOSITORY = ":repository:"
#: How many names of each kind one record remembers; a name past it is compared again.
_REMEMBERED = 2000


@dataclass(frozen=True)
class Placement:
    """Where a sighting of a member of a case goes.

    *own*: the sighting to record instead, under its own key. Else the member is updated, its devices kept;
    *waiting* are the names it takes beside them until the inventory can be read. *some*: the sighting speaks for
    some of the devices the member names, so the running version it states is not the one of the others (#6739).
    """

    own: SignalInput | None = None
    waiting: frozenset[str] = frozenset()
    some: bool = False


def own_key(row: Any) -> str:
    """The dedupe key of the signal that carries the devices the closed case of *row* did not hold (pure)."""
    return f"{row.trigger_path}:member:{row.id}"


def _values(raw: Any) -> list[Any]:
    return raw if isinstance(raw, list) else [] if raw is None else [raw]


def _folded(value: Any) -> str:
    from app.services.ctem.core.folded_text import fold

    return fold(value) if isinstance(value, str) else ""


def _named(evidence: Mapping[str, Any]) -> set[str]:
    return {f for key in _DEVICE_KEYS for v in _values(evidence.get(key)) if (f := _folded(v))}


def without(evidence: Mapping[str, Any], names: Iterable[str]) -> dict[str, Any]:
    """*evidence* naming none of the devices *names* (pure)."""
    dropped = set(names)
    out = dict(evidence)
    for key in _DEVICE_KEYS:
        if key not in out:
            continue
        kept = [v for v in _values(out[key]) if _folded(v) not in dropped]
        if not kept:
            del out[key]
        elif isinstance(out[key], list):
            out[key] = kept
    return out


def keep_devices(
    before: Mapping[str, Any], merged: Mapping[str, Any], incoming: Mapping[str, Any], waiting: frozenset[str]
) -> dict[str, Any]:
    """*merged* naming the devices of *before*, and those of *incoming* that are *waiting* (pure)."""
    from app.services.ctem_signals import MAX_EVIDENCE_CHARS

    held = _named(before)

    def named(facts: Mapping[str, Any]) -> dict[str, Any]:
        out = {k: v for k, v in facts.items() if k not in _DEVICE_KEYS}
        for key in _DEVICE_KEYS:
            added = [v for v in _values(incoming.get(key)) if _folded(v) in waiting - held]
            if added:
                out[key] = [*_values(before.get(key)), *added]
            elif key in before:
                out[key] = before[key]
        return out

    out = named(merged)
    return out if len(repr(out)) <= MAX_EVIDENCE_CHARS else named(before)


def _restored(evidence: Mapping[str, Any], held: Devices, decision: Any) -> dict[str, Any]:
    """*evidence* naming the devices *held* at the close, and no other (pure)."""
    from app.services.ctem_primary_assets import decision_assets

    known = {*held.names, *held.addresses, *held.ids}
    out = without(evidence, _named(evidence) - known)
    # What the gate decision proved is read from the decision, never from the evidence.
    missing = known - _named(out) - {_folded(a) for a in decision_assets(decision)}
    addresses = [a for a in held.addresses if a in missing]
    names = [n for n in (*held.names, *held.ids) if n in missing and n not in addresses]
    for key, values in (
        (next((k for k in _NAME_KEYS if k in evidence and k != "asset"), "assets"), names),
        ("urls", [a for a in addresses if "://" in a]),
        ("ips", [a for a in addresses if "://" not in a]),
    ):
        if values:
            out[key] = [*_values(out.get(key)), *values]
    return out


def _one_object(seen: Devices, held: Devices) -> bool:
    """Whether both name one device, or one code repository, that they share an identifier of (pure)."""
    shared = {*seen.names, *seen.ids} & {*held.names, *held.ids}
    return bool(shared) and ((seen.one and held.one) or any(_REPOSITORY in value for value in shared))


async def _record_of(db: AsyncSession, case: Any, row: Any) -> Any:
    """The ``covered_devices`` event of *row* written since *case* closed, else ``None``."""
    query = (
        select(CtemCaseEvent)
        .where(
            CtemCaseEvent.case_id == case.id,
            CtemCaseEvent.kind == COVERED_KIND,
            CtemCaseEvent.issue == f"signal:{row.id}",
        )
        .order_by(CtemCaseEvent.at.asc())
    )
    if case.state_since is not None:
        query = query.where(CtemCaseEvent.at >= case.state_since)
    return (await db.execute(query.limit(1))).scalars().first()


def _remembered(event: Any) -> tuple[list[str], list[str]]:
    """The names *event* found to be devices of the case, and those found not to be (pure)."""
    try:
        held = json.loads(event.evidence or "")
        return list(held.get("same") or []), list(held.get("apart") or [])
    except (AttributeError, TypeError, ValueError):
        return [], []


async def place(
    db: AsyncSession,
    signal_id: uuid.UUID,
    case_id: uuid.UUID,
    held: Any,
    clean: SignalInput,
    *,
    at: datetime,
    claims: bool = False,
) -> Placement | None:
    """Where the sighting *clean* of the signal *signal_id*, a member of *case_id*, goes; ``None``: as any other.

    *held* is the evidence of the signal; *claims*: the sighting is a changed claim, which takes the member out of a
    closed case (#6416). The caller holds the row lock. Reads nothing when both name the same.
    """
    from app.services import ctem_case_loop as loop
    from app.services.ctem.core.system_actor import SYSTEM_ACTOR
    from app.services.ctem_accepted_device import signal_sides
    from app.services.ctem_open_devices import place_open

    if clean.subject_kind not in _SUBJECTS or _named(clean.evidence) == _named(held or {}):
        return None
    state = await db.scalar(select(CtemCase.state).where(CtemCase.id == case_id))
    if state is None or (claims and state not in OPEN_STATES):
        return None
    case = await db.get(CtemCase, case_id)
    row = await db.get(CtemSignal, signal_id, populate_existing=True)
    if case is None or row is None or row.subject_kind not in _SUBJECTS:
        return None
    fix = loop.fix_of(row)
    if not compares_devices(row, fix.key):
        return None
    if state in OPEN_STATES:
        return await place_open(db, row, clean, at=at)
    seen = named_devices(clean.subject_kind, clean.subject_ref, clean.evidence)
    known = named_devices(row.subject_kind, row.subject_ref, row.evidence, row.decision)
    event = await _record_of(db, case, row)
    owed = event is not None and event.to_value is None
    if owed and (record := recorded_member(event.evidence)) is not None:
        known = record.devices  # The member still names devices not compared.
    listed = {*known.names, *known.addresses, *known.ids}
    if listed.issuperset(seen.names) or _one_object(seen, known):
        return Placement()
    same, apart = _remembered(event)
    unlisted = [n for n in seen.names if n not in listed and n not in same]
    unknown = [n for n in unlisted if n not in apart]
    if unknown:
        if event is None:
            event = CtemCaseEvent(
                case_id=case.id,
                actor=SYSTEM_ACTOR,
                kind=COVERED_KIND,
                at=at,
                issue=f"signal:{row.id}",
                evidence=covered_record(member_of(row)),
            )
            db.add(event)
        members = (await case_members(db, [case])).get(case.id, [])
        about = members_about(row, Decision(case, {"members": members}), signal_sides(row, fix)[1])
        covered = await devices_covered(db, row.organization_id, seen, [[m.devices for m in about]])
        if covered is None:
            logger.info("CTEM #6728: sighting of signal %s waits, its devices not compared", row.id)
            event.to_value = None
            return Placement(waiting=frozenset(unknown))
        same += [n for n, by in covered.items() if by and n not in listed and n not in same]
        apart += [n for n in unknown if not covered.get(n)]
        record = json.loads(event.evidence or "{}")
        event.evidence = json.dumps({**record, "same": same[-_REMEMBERED:], "apart": apart[-_REMEMBERED:]})
        event.to_value = None if owed else COMPARED
    if all(n in same for n in unlisted):
        return Placement()
    logger.info("CTEM #6728: sighting of signal %s names a device closed case %s did not hold", row.id, case.id)
    evidence = without(clean.evidence, {*listed, *same})
    return Placement(own=replace(clean, evidence=evidence, dedupe_key=own_key(row), legacy_dedupe_key=None))


def waiting_members_select(before: datetime, size: int) -> Any:
    """The members of closed cases whose devices are to be compared, tried before *before*, oldest attempt first."""
    from app.services.ctem.signals.gate_clock import recheck_clock

    return (
        select(CtemSignal, CtemCaseEvent, CtemCase)
        .select_from(CtemCaseEvent)
        .join(CtemCase, CtemCase.id == CtemCaseEvent.case_id)
        .join(
            CtemSignal,
            (CtemSignal.organization_id == CtemCase.organization_id)
            & (CtemSignal.case_id == CtemCase.id)
            & (CtemCaseEvent.issue == "signal:" + cast(CtemSignal.id, String)),
        )
        .where(text(COVERED_WAITING_WHERE), CtemCase.state.not_in(OPEN_STATES), recheck_clock() < before)
        .order_by(recheck_clock())
        .limit(size)
    )


async def settle(
    db: AsyncSession, row: CtemSignal, event: CtemCaseEvent, case: CtemCase, *, at: datetime
) -> tuple[str, CtemSignal | None]:
    """Give the member *row* back the devices its case closed with, and read the sighting that changed them again.

    Answers ``new device`` with the signal the gate is to decide, ``unread``, or ``held``. A replay is no sighting:
    the count stays.
    """
    from app.services import ctem_case_loop as loop
    from app.services import ctem_cases as rules
    from app.services import ctem_scope_gate_store as store
    from app.services import ctem_signals as signals

    event.to_value = COMPARED
    since = rules.as_utc(case.state_since)
    record = recorded_member(event.evidence)
    if record is None or (since is not None and (rules.as_utc(event.at) or since) < since):
        return "held", None  # Written on an earlier close: the case was reopened since.
    if row.subject_kind not in _SUBJECTS or not compares_devices(row, loop.fix_of(row).key):
        return "held", None
    said, seen = dict(row.evidence or {}), row.seen_count
    row.evidence = _restored(said, record.devices, row.decision)
    await db.flush()
    own = await db.scalar(
        select(CtemSignal).where(
            CtemSignal.organization_id == row.organization_id,
            CtemSignal.recorded_by == row.recorded_by,
            CtemSignal.dedupe_key == own_key(row),
        )
    )
    newer = dict(own.evidence or {}) if own is not None else {}
    signal, created = await signals.record_signal(
        db,
        organization_id=row.organization_id,
        signal=signals.SignalInput(
            trigger_path=row.trigger_path,
            source_provider=row.source_provider,
            subject_kind=row.subject_kind,
            subject_ref=row.subject_ref,
            lens=row.lens,
            source_external_id=row.source_external_id,
            subject_label=row.subject_label,
            observed_at=row.observed_at,
            evidence=said,
            dedupe_key=row.dedupe_key,
        ),
        recorded_via=row.recorded_via,
        recorded_by=row.recorded_by,
        now=at,
        recorded_by_agent_id=row.recorded_by_agent_id,
        recorded_by_run_id=row.recorded_by_run_id,
    )
    if signal.id == row.id:
        row.seen_count = seen
        return ("held" if event.to_value else "unread"), None
    if own is not None and signal.id == own.id:
        # The sighting read again is older than what this signal names: it adds its devices, it replaces none.
        replayed = dict(signal.evidence or {})
        signal.evidence = keep_devices(newer, replayed, replayed, frozenset(_named(replayed)))
    return ("new device", signal) if created or store.re_decided_on_sighting(signal) else ("held", None)


__all__ = [
    "Placement",
    "keep_devices",
    "own_key",
    "place",
    "settle",
    "waiting_members_select",
    "without",
]
