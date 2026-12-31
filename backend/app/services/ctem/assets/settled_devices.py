# SPDX-License-Identifier: Apache-2.0

"""#6685: which devices a signal is about, and which of them a closed case never covered.

Read by the #5902 hold (:mod:`app.services.ctem.scoping.settled_relevance`). The subject of a CVE signal is the CVE,
so comparing subjects makes every device a member of the case that closed that CVE. The devices are compared:

- :func:`named_devices`: what a signal names, from its subject when it is an asset, its evidence and the assets
  its gate decision proved. The evidence is always read: the asset list of a decision stops at the profile's cap;
- :func:`affected_names`: the names an affected version is proven on: the asset of a hop the gate verified, and
  the devices the evidence names when it states a version somebody read;
- :func:`devices_outside`: the names of a signal that are no device of the closed case. The inventory asset each
  name resolves to is compared (:func:`app.services.ctem.assets.signal_assets.affected_hosts`): ``host-a`` and
  ``HOST-A.corp.example`` are one device, and two devices sharing one name are two. ``None`` when the inventory
  cannot be read: names alone never decide.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.services.ctem.assets import (
    case_assets,
    finding_reference,
    fixed_version,
    identifier_index,
    object_references,
    opaque_ids,
    primary_assets,
    signal_assets,
    signal_facts,
    stated_versions,
    version_verdict,
)
from app.services.ctem.core import declared_signals, folded_text

logger = logging.getLogger(__name__)

_HOST_KEYS: tuple[str, ...] = ("assets", "asset", "hostnames", "hosts")
_ADDRESS_KEYS: tuple[str, ...] = ("urls", "ips")

#: What a name stands for: ``("asset", id)``, ``("several", ids)`` or, unknown to the inventory, ``("name", name)``.
Identity = tuple[str, Any]


@dataclass(frozen=True)
class Devices:
    """The devices a signal names, folded.

    *addresses* are the URLs and IPs beside the names, read only when the inventory ties one to an asset. *ids*
    are the opaque identifiers beside the names. *one*: every value identifies the same device.
    """

    names: tuple[str, ...] = ()
    addresses: tuple[str, ...] = ()
    ids: tuple[str, ...] = ()
    one: bool = False


def _dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _identified(named: Sequence[str], addresses: Sequence[str], *, one: bool) -> Devices:
    """The devices of *named*, by the best each is known by: a name, else an identifier, else an address (pure).

    The reference of an object (``openaev asset <id>``, #6699) is no second device beside any of them (#7465): it is
    compared only when nothing else names the device.
    """
    references = [n for n in named if object_references.object_reference(n) is not None]
    given = [n for n in named if n not in references]
    names = [n for n in given if not opaque_ids.is_opaque_identifier(n)]
    ids = [n for n in given if opaque_ids.is_opaque_identifier(n)]
    if not names:
        # Nothing else names the device: the identifier, else the address, is all there is to compare.
        names, ids, addresses = (ids, [], addresses) if ids else (list(addresses), [], [])
    return Devices(tuple(names or references), tuple(addresses), tuple(ids), one=one)


def stored_devices(names: Iterable[str], addresses: Iterable[str], ids: Iterable[str], *, one: bool) -> Devices:
    """The :class:`Devices` a record holds; one written before #7465 may list a reference among its names (pure)."""
    names, addresses, ids = tuple(names), tuple(addresses), tuple(ids)
    if any(object_references.object_reference(n) is not None for n in names):
        return _identified((*names, *ids), addresses, one=one)
    return Devices(names, addresses, ids, one=one)


def named_devices(subject_kind: Any, subject_ref: Any, evidence: Any, decision: Any = None) -> Devices:
    """The devices a signal is about (pure)."""
    ev = _dict(evidence)
    subject = [str(subject_ref or "")] if str(subject_kind or "") == "asset" else []
    given = [*subject, *signal_facts.evidence_values(ev, _HOST_KEYS), *primary_assets.decision_assets(decision)]
    named = list(
        dict.fromkeys(f for n in given if not finding_reference.finding_ref_id(n) and (f := folded_text.fold(n)))
    )
    addresses = signal_facts.evidence_values(ev, _ADDRESS_KEYS)
    one = str(ev.get("event") or "") in declared_signals.ONE_DEVICE_EVENTS
    return _identified(named, addresses, one=one)


def _at_or_above_fix(running: Any, fixed: Any) -> bool:
    """Whether every stated *running* version is at or above *fixed* on its own release line (pure).

    A version of another line, or one that does not compare, proves nothing.
    """
    if (line := version_verdict.build_line(str(fixed or ""))) is not None:
        # #6721: the line of a Windows build is its first three parts: 10.0 alone is every release since 2015.
        stated = running if isinstance(running, list) else [running]
        if any(version_verdict.build_line(str(v)) != line for v in stated if v):
            return False
    fix = fixed_version.parse_version(str(fixed or ""))
    versions = [fixed_version.parse_version(str(v)) for v in (running if isinstance(running, list) else [running]) if v]
    if fix is None or not versions:
        return False
    return all(v is not None and v >= fix and v[1][:2] == fix[1][:2] for v in versions)


def states_affected_version(evidence: Any) -> bool:
    """Whether *evidence* states a version somebody read, not one at or above the fix beside it (pure).

    The version fact is the gate's own (``stated_versions.has_version_fact``), so what confirms a signal counts.
    """
    ev = _dict(evidence)
    if not stated_versions.has_version_fact(ev) or stated_versions.version_inferred(ev):
        return False
    raw = ev.get("fixes")
    fixes = [f for f in raw if isinstance(f, dict)] if isinstance(raw, list) else []
    fixed = ev.get("fixed_version")
    stated = [(ev.get(key), fixed) for key in ("running_version", "installed_version")]
    stated += [(f.get("running_versions"), f.get("fixed_version") or fixed) for f in fixes]
    stated = [(running, fix) for running, fix in stated if stated_versions.states_version(running)]
    return not stated or not all(_at_or_above_fix(running, fix) for running, fix in stated)


def affected_names(signal: Any) -> frozenset[str]:
    """The names of *signal* an affected version is proven on, folded (pure).

    One version stated for several devices is read as the gate reads it: it holds for every device the evidence
    names. A version stated with no device beside it is tied to none.
    """
    decision, evidence = _dict(getattr(signal, "decision", None)), _dict(getattr(signal, "evidence", None))
    reached = _dict(decision.get("reconcile")).get("primary_assets")
    hops: list[Any] = list(reached) if isinstance(reached, list) else []
    sources = _dict(decision.get("scope")).get("sources")
    for entry in sources if isinstance(sources, list) else []:
        chain = _dict(entry).get("chain")
        hops += chain if isinstance(chain, list) else []
    names = [
        folded_text.fold(h.get("asset")) for h in hops if isinstance(h, dict) and h.get("version_verified") is True
    ]
    if states_affected_version(evidence):
        stated = named_devices(getattr(signal, "subject_kind", None), getattr(signal, "subject_ref", None), evidence)
        names += [*stated.names, *stated.addresses]
    return frozenset(n for n in names if n)


def _identities(devices: Devices, candidates: Mapping[str, tuple[str, ...]]) -> dict[str, frozenset[Identity]]:
    """What each name of *devices* stands for, by the inventory assets each matches (pure).

    An ambiguous name is the one candidate the same signal names on its own, as the case page settles it.
    """
    tied = [a for a in devices.addresses if len(candidates.get(a, ())) == 1]
    listed = [*devices.names, *tied, *(devices.ids if devices.one else ())]
    out: dict[str, frozenset[Identity]] = {}
    for host in signal_assets.affected_hosts(listed, candidates).hosts:
        if host.asset is not None:
            identity: frozenset[Identity] = frozenset({("asset", host.asset)})
        elif host.candidates:
            identity = frozenset({("several", frozenset(host.candidates))})
        else:
            identity = frozenset(("name", n) for n in host.names)
        out.update(dict.fromkeys(host.names, identity))
    if not devices.one:
        return out
    # One device: its identifier says which asset it is before a name two devices may share.
    by_id = {i for n in devices.ids for i in out.get(n, ()) if i[0] == "asset"}
    named = {i for n in (*devices.names, *tied) for i in out.get(n, ())}
    whole = by_id or {i for i in named if i[0] == "asset"} or {i for i in named if i[0] == "several"} or named
    return dict.fromkeys((*devices.names, *tied), frozenset(whole))


async def _candidates(
    db: AsyncSession, organization_id: uuid.UUID, names: Sequence[str]
) -> dict[str, tuple[str, ...]] | None:
    """Per name, the inventory assets it matches; ``None`` when the inventory cannot be read."""
    try:
        index = await identifier_index.held_identifier_index(organization_id)
        if index is None:
            return None
        async with db.begin_nested():
            found = await case_assets.name_candidates(db, organization_id, names, index=index)
    except Exception:
        logger.warning("CTEM #6685: inventory not read, the devices of a signal cannot be compared", exc_info=True)
        return None
    return {name: tuple(asset_id for asset_id, _label in hits) for name, hits in found.items()}


async def devices_outside(
    db: AsyncSession, organization_id: uuid.UUID, devices: Devices, members: Iterable[Devices]
) -> tuple[str, ...] | None:
    """The names of *devices* that are no device of *members*; ``None`` when the inventory cannot be read.

    A name the inventory does not hold is compared as written. A name several assets carry is a member's when the
    members cover all of these assets, or name nothing more precise either.
    """
    covered = await devices_covered(db, organization_id, devices, [list(members)])
    return None if covered is None else tuple(n for n, by in covered.items() if not by)


async def devices_covered(
    db: AsyncSession,
    organization_id: uuid.UUID,
    devices: Devices,
    groups: Sequence[Sequence[Devices]],
    *,
    pinned: Mapping[str, str] | None = None,
) -> dict[str, tuple[int, ...]] | None:
    """Per name of *devices*, the *groups* of members that hold it, as :func:`devices_outside` compares (#6703).

    The first group that holds the name, or the groups that together hold every asset a shared name may be; empty
    when none does. ``None`` when the inventory cannot be read. *pinned* maps a name of *devices* to the asset its
    case already settled it on (#6688): that name is never looked up for them, only for the members.
    """
    named = [m for group in groups for m in group if m.names]
    if not devices.names or not named:
        return {name: () for name in devices.names}
    every = [v for d in (devices, *named) for v in (*d.names, *d.addresses, *d.ids)]
    candidates = await _candidates(db, organization_id, list(dict.fromkeys(every)))
    if candidates is None:
        return None
    own = {**candidates, **{name: (asset_id,) for name, asset_id in (pinned or {}).items()}}
    holder: dict[Identity, int] = {}
    for index, group in enumerate(groups):
        for member in group:
            for identity in (_identities(member, candidates) if member.names else {}).values():
                for one in identity:
                    holder.setdefault(one, index)

    def holders(identity: Identity) -> tuple[int, ...]:
        kind, value = identity
        if identity in holder:
            return (holder[identity],)
        if kind == "several" and all(("asset", a) in holder for a in value):
            return tuple(sorted({holder["asset", a] for a in value}))
        return ()

    return {
        name: next((by for one in identity if (by := holders(one))), ())
        for name, identity in _identities(devices, own).items()
    }


async def distinct_names(db: AsyncSession, organization_id: uuid.UUID, groups: Iterable[Devices]) -> list[str]:
    """One name per device of *groups*, the first each is given; as written when the inventory cannot be read."""
    named = [devices for devices in groups if devices.names]
    every = list(dict.fromkeys(v for d in named for v in (*d.names, *d.addresses, *d.ids)))
    candidates = (await _candidates(db, organization_id, every) if every else None) or {}
    seen: dict[frozenset[Identity], str] = {}
    for devices in named:
        stands_for = _identities(devices, candidates)
        for name in devices.names:
            seen.setdefault(stands_for.get(name) or frozenset({("name", name)}), name)
    return list(seen.values())


__all__ = [
    "Devices",
    "affected_names",
    "devices_covered",
    "devices_outside",
    "distinct_names",
    "named_devices",
    "states_affected_version",
    "stored_devices",
]
