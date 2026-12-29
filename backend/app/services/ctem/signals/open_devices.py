# SPDX-License-Identifier: Apache-2.0

"""#6739: an open case keeps a device until its source says it is gone, or the device is checked.

A signal keyed by its subject (a CVE) is updated in place by a later sighting, which replaced the devices it names. On
a member of an open case the device named before left the case, and the case could close while it was never fixed.
:func:`place_open` reads each such sighting, called by :func:`app.services.ctem.scoping.device_places.place`:

- the source sent its whole list for this finding (``SignalInput.whole_device_list``): the list replaces the stored
  one. A device it no longer names leaves the case, with a note in the case history. A device listed under another name
  has not left;
- otherwise the sighting speaks for the devices it names and no other. The signal keeps its devices, and one it does
  not hold gets a signal of its own (the chain of ``ctem_member_devices.own_key``), which the gate decides and which
  joins the case. One signal per device matters: the version and the date of a signal are read for every device it
  names, so a device seen fixed would close the case for one that is not.

When the inventory cannot be read a whole list drops nothing, and the names of a sighting are compared as written.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import replace
from datetime import datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ctem_case import CtemCaseEvent
from app.models.ctem_signal import CtemSignal
from app.services.ctem.assets.settled_devices import Devices, devices_covered, devices_outside, named_devices
from app.services.ctem.signals.member_devices import Placement, _folded, _named, _one_object, own_key, without

if TYPE_CHECKING:
    from app.services.ctem.signals.signals import SignalInput

#: How many devices one note names; the others are counted.
_NOTED = 20


def keep_running_versions(before: Mapping[str, Any], merged: Mapping[str, Any]) -> dict[str, Any]:
    """*merged* with the running versions of *before*: those of a sighting that speaks for some devices only (pure)."""
    from app.services.ctem.signals.signals import VERSION_READING_KEYS, _without_running_versions

    out = {k: v for k, v in merged.items() if k not in VERSION_READING_KEYS}
    out |= {k: before[k] for k in VERSION_READING_KEYS if before.get(k) is not None}
    if before.get("fixes"):
        out["fixes"] = before["fixes"]
    elif out.get("fixes"):
        out["fixes"] = _without_running_versions(out["fixes"])
    return out


def decision_without(decision: Any, names: set[str]) -> Any:
    """The gate *decision* naming none of the devices *names*, folded (pure)."""
    if not isinstance(decision, dict) or not names:
        return decision

    def assets(raw: Any) -> Any:
        return [a for a in raw if _folded(a) not in names] if isinstance(raw, list) else raw

    def hops(raw: Any) -> Any:
        if not isinstance(raw, list):
            return raw
        return [h for h in raw if not (isinstance(h, dict) and _folded(h.get("asset")) in names)]

    out = dict(decision)
    if isinstance(reconcile := out.get("reconcile"), dict):
        kept = dict(reconcile)
        for key, read in (("assets", assets), ("unmatched_assets", assets), ("primary_assets", hops)):
            if key in kept:
                kept[key] = read(kept[key])
        out["reconcile"] = kept
    scope = out.get("scope")
    if isinstance(scope, dict) and isinstance(scope.get("sources"), list):
        sources = [
            {**s, "chain": hops(s["chain"])} if isinstance(s, dict) and "chain" in s else s for s in scope["sources"]
        ]
        out["scope"] = {**scope, "sources": sources}
    return out


def gone_text(provider: str | None, subject: str, names: Sequence[str]) -> str:
    """The sentence the case history shows for the devices *names* a source dropped from its list (pure)."""
    from app.services.ctem.signals.signals import provider_name

    listed = ", ".join(names[:_NOTED]) + (f" and {len(names) - _NOTED} more" if len(names) > _NOTED else "")
    them = "it" if len(names) == 1 else "them"
    return f"{provider_name(provider)} no longer lists {listed} for {subject}. This finding no longer counts {them}."


def _renamed(seen: Devices, held: Devices) -> bool:
    """Whether a whole list names the one device the signal held, under another name (pure)."""
    shared = {*seen.names, *seen.ids} & {*held.names, *held.ids}
    return _one_object(seen, held) or (bool(shared) and len(seen.names) == len(held.names) == 1)


def _spelled(evidence: Mapping[str, Any], name: str) -> str:
    """*name* as *evidence* writes it (pure)."""
    from app.services.ctem.signals.member_devices import _DEVICE_KEYS, _values

    written = (v for key in _DEVICE_KEYS for v in _values(evidence.get(key)) if _folded(v) == name)
    return next((" ".join(str(v).split()) for v in written), name)


async def _whole_list(
    db: AsyncSession, row: CtemSignal, held: Devices, seen: Devices, clean: SignalInput, *, at: datetime
) -> Placement | None:
    """The devices of *row* its source no longer lists leave the case; ``None``: the list replaces the stored one."""
    from app.services.ctem.core.system_actor import SYSTEM_ACTOR

    if set(held.names) <= set(seen.names) or _renamed(seen, held):
        return None
    gone = await devices_outside(db, row.organization_id, held, [seen])
    if gone is None:
        # Nothing says which device left: both lists are kept until a later one can be compared.
        return Placement(waiting=frozenset(_named(clean.evidence)), some=True)
    if not gone:
        return None
    # The decision names the same devices as the inventory does.
    decided = named_devices(row.subject_kind, row.subject_ref, {}, row.decision)
    covered = await devices_covered(db, row.organization_id, decided, [[Devices(names=gone)], [seen]]) or {}
    row.decision = decision_without(row.decision, {*gone, *(n for n, by in covered.items() if by == (0,))})
    evidence = row.evidence or {}
    db.add(
        CtemCaseEvent(
            case_id=row.case_id,
            actor=SYSTEM_ACTOR,
            kind="note",
            at=at,
            issue=f"signal:{row.id}",
            reason=gone_text(row.source_provider, row.subject_ref, [_spelled(evidence, n) for n in gone]),
        )
    )
    await db.flush()  # The caller reads the row again.
    return None


async def _chain(db: AsyncSession, row: CtemSignal) -> tuple[list[CtemSignal], str]:
    """The signals recorded for the devices *row* did not hold, whatever their case, and the next free key."""
    # One read: a flaw seen on many devices has as many signals.
    owned = await db.execute(
        select(CtemSignal).where(
            CtemSignal.organization_id == row.organization_id,
            CtemSignal.recorded_by == row.recorded_by,
            CtemSignal.subject_kind == row.subject_kind,
            func.lower(CtemSignal.subject_ref) == func.lower(row.subject_ref),
            CtemSignal.dedupe_key.contains(":member:", autoescape=True),
        )
    )
    by_key = {signal.dedupe_key: signal for signal in owned.scalars()}
    found: list[CtemSignal] = []
    key = own_key(row)
    while (following := by_key.pop(key, None)) is not None:
        found.append(following)
        key = own_key(following)
    return found, key


async def place_open(db: AsyncSession, row: CtemSignal, clean: SignalInput, *, at: datetime) -> Placement | None:
    """Where the sighting *clean* of *row*, a member of an open case, goes; ``None``: as any other.

    The caller holds the row lock and has checked that the subject is a flaw or a software, not the device.
    """
    held = named_devices(row.subject_kind, row.subject_ref, row.evidence)
    seen = named_devices(clean.subject_kind, clean.subject_ref, clean.evidence)
    if not held.names:
        return None
    if not seen.names:
        return Placement()  # It says nothing of the devices.
    if clean.whole_device_list:
        return await _whole_list(db, row, held, seen, clean, at=at)
    some = Placement(some=len(held.names) > 1 and not set(held.names) <= set(seen.names))
    if {*held.names, *held.addresses, *held.ids}.issuperset(seen.names) or _one_object(seen, held):
        return some
    chain, free_key = await _chain(db, row)
    groups = [held, *(named_devices(s.subject_kind, s.subject_ref, s.evidence) for s in chain)]
    by = await devices_covered(db, row.organization_id, seen, [[group] for group in groups])
    if by is None:
        by = {
            name: next(((i,) for i, g in enumerate(groups) if name in (*g.names, *g.addresses, *g.ids)), ())
            for name in seen.names
        }
    new = {name for name, holders in by.items() if not holders}
    if new:
        # Only its new devices: those another signal holds keep what that signal says of them.
        evidence = without(clean.evidence, set(seen.names) - new)
        return Placement(own=replace(clean, evidence=evidence, dedupe_key=free_key, legacy_dedupe_key=None))
    if any(len(holders) != 1 or holders == (0,) for holders in by.values()):
        return some
    holder = chain[min(holders[0] for holders in by.values()) - 1]
    return Placement(own=replace(clean, dedupe_key=holder.dedupe_key, legacy_dedupe_key=None))


__all__ = ["decision_without", "gone_text", "keep_running_versions", "place_open"]
