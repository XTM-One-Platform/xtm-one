# SPDX-License-Identifier: Apache-2.0

"""#6728: a member of a closed case keeps the devices it was closed with; a new device gets a signal of its own.

A signal keyed by its subject (a CVE) is updated in place by a later sighting, which replaces the devices it names.
On a member of a closed case that hid the new device behind the decision, and took from the case the device it had
decided. :func:`~app.services.ctem.scoping.device_places.place` reads each such sighting, called by :func:`app.services.ctem.cases.signal_record.record_signal`:

- every device is one the case held, whatever name it goes by: the member is updated, its devices kept as they were;
- a device is new: the sighting is recorded under a key of its own (:func:`own_key`), naming only the devices the case
  did not hold, and the gate decides that signal as any other. The member is not touched. The next sighting of the
  same device meets the same signal, so a source that alternates between two devices opens one case, once;
- the inventory cannot be read: nothing is decided. The member keeps the new names beside its own, and
  :func:`~app.services.ctem.cases.device_settle.settle`, run by the pass of :mod:`app.services.ctem.cases.settled_recheck`, reads the sighting again.

The inventory is read only for a name not compared before: the ``covered_devices`` event of the case keeps what each
name was found to be (``same``, ``apart``). Its ``to_value`` is empty while a comparison is owed, so :func:`~app.services.ctem.cases.device_settle.settle`
also takes the members a sighting had changed before this rule.

Only a decision about a flaw or its fix is read (``compares_devices``), and only when the flaw or the software is the
subject of the signal: one whose subject is the device itself never changes device. The member of an open case follows
:mod:`app.services.ctem.signals.open_devices` (#6739). The caller commits.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import String, cast, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ctem_case import COVERED_WAITING_WHERE, OPEN_STATES, CtemCase, CtemCaseEvent
from app.models.ctem_signal import CtemSignal
from app.services.ctem.assets.settled_devices import Devices
from app.services.ctem.signals.case_link import COVERED_KIND

if TYPE_CHECKING:
    from app.services.ctem.signals.signals import SignalInput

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
    from app.services.ctem.signals.signals import MAX_EVIDENCE_CHARS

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
    from app.services.ctem.assets.primary_assets import decision_assets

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




__all__ = [
    "Placement",
    "keep_devices",
    "own_key",
    "waiting_members_select",
    "without",
]
