# SPDX-License-Identifier: Apache-2.0

"""Which inventory asset the device of a case signal is, and the name the case gives it: one notion of device (#6688).

A signal of an EDR carries the id its source gives the device (:func:`device_id_of`). The inventory holds that id as a
source record, on one asset: the signal is about that asset, whatever its name matches. A name two devices share, or
one a renamed laptop left behind, never decides against it.

- Two device ids of ONE asset (a computer enrolled again, #6627) are one device.
- An id the inventory does not hold is a device it does not know: its ambiguous name is never settled on a guess.
- A signal with no device id is named as before.

The rest of a case works on names (its list, its title, its owner ratio, the pass that closes it). So the device
travels as a name of its own (:func:`label_assets`): the inventory's name, followed by the start of the asset id when
two devices of the case share it. The page folds its issues with it (``ctem_case_assets.fold_found``); whoever reads
the signals themselves asks :func:`signal_names`.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, NamedTuple

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

#: Device ids one statement binds at most.
BATCH = 1000


class DeviceAsset(NamedTuple):
    """The one inventory asset a device id belongs to."""

    id: str
    name: str


def device_id_of(provider: Any, external_id: Any, evidence: Any) -> str:
    """The id its source gives the one device a signal is about, ``""`` when it names none (pure).

    The finding of an EDR is keyed ``<device id>:<finding>`` and lists the device id among its assets; a control
    member keeps it in ``evidence.device_id`` (#5987). The key is read first: evidence folded from another signal
    never changes it.
    """
    from app.services.inventory.asset_identity import is_edr

    held: Mapping[str, Any] = evidence if isinstance(evidence, Mapping) else {}
    head, found, _finding = str(external_id or "").partition(":")
    assets = held.get("assets")
    if found and head and isinstance(assets, list) and head in assets and is_edr(str(provider or "").strip().lower()):
        return head
    return str(held.get("device_id") or "").strip()


def device_of(signal: Any) -> str:
    """:func:`device_id_of` of a signal, or of a row with ``device_id`` and ``device_assets`` for its evidence (pure)."""
    evidence = getattr(signal, "evidence", None)
    if hasattr(signal, "device_assets"):
        evidence = {"device_id": signal.device_id, "assets": signal.device_assets}
    return device_id_of(getattr(signal, "source_provider", None), getattr(signal, "source_external_id", None), evidence)


async def assets_by_device(
    db: AsyncSession, organization_id: uuid.UUID, device_ids: Iterable[str]
) -> dict[str, DeviceAsset]:
    """Per device id, the one asset whose source record carries it; an id on no asset, or on several, is left out.

    Raises when the inventory cannot be read: not read is never "not held".
    """
    from app.models.organization_asset import OrganizationAsset, OrganizationAssetSource

    asset, source = OrganizationAsset, OrganizationAssetSource
    wanted = sorted({d for d in device_ids if d})
    found: dict[str, dict[str, str]] = {}
    for start in range(0, len(wanted), BATCH):
        rows = await db.execute(
            select(source.external_id, asset.id, asset.name)
            .join(asset, asset.id == source.asset_id)
            .where(
                source.organization_id == organization_id,
                asset.organization_id == organization_id,
                source.external_id.in_(wanted[start : start + BATCH]),
            )
        )
        for external_id, asset_id, name in rows.all():
            found.setdefault(str(external_id), {})[str(asset_id)] = str(name or "")
    return {d: DeviceAsset(*next(iter(hits.items()))) for d, hits in found.items() if len(hits) == 1}


def _same_host(left: str, right: str) -> bool:
    """Whether two names are one host written two ways: spelling, or a hostname and its FQDN (pure)."""
    from app.services.ctem_case_assets import loose_key

    if loose_key(left) == loose_key(right):
        return True
    return loose_key(left.partition(".")[0]) == loose_key(right.partition(".")[0])


def plain_name(label: str, asset_id: str) -> str:
    """*label* without the start of the asset id :func:`label_assets` gave it (pure)."""
    return label.removesuffix(f" ({asset_id[:8]})")


def label_assets(
    assets: Mapping[str, tuple[str, Sequence[str]]], *, pinned: Collection[str], apart: Collection[str] = ()
) -> dict[str, str]:
    """Per asset id of one case, the name the case gives it: no two of them alike when a device id decided (pure).

    *assets* maps an asset id to its inventory name and the names the signals pinned to it give (none when a name
    alone leads to it). It is called by its inventory name; by the name its signals give when they do not know that
    one (a renamed laptop), so a reader finds it. *pinned* are the ids a device id decided, *apart* the folded names
    the case also gives to a device nobody could tell. A name shared then carries the start of the asset id.
    """
    from app.services.ctem_case_assets import asset_key
    from app.services.ctem_primary_assets import is_opaque_identifier

    base: dict[str, str] = {}
    for asset_id, (name, given) in assets.items():
        readable = sorted({n for n in given if asset_key(n) and not is_opaque_identifier(n)}, key=asset_key)
        known = not readable or any(_same_host(name, n) for n in readable)
        base[asset_id] = name if known and asset_key(name) else (readable or [name or asset_id])[0]
    groups: dict[str, list[str]] = {}
    for asset_id, name in base.items():
        groups.setdefault(asset_key(name), []).append(asset_id)
    for key, ids in groups.items():
        if any(i in pinned for i in ids) and (len(ids) > 1 or key in apart):
            for asset_id in ids:
                base[asset_id] = f"{base[asset_id]} ({asset_id[:8]})"
    return base


def _ref(signal: Any) -> str:
    """What tells *signal* from the others of its case: its id, else (not stored yet) the object itself (pure)."""
    return str(getattr(signal, "id", None) or f"#{id(signal)}")


@dataclass(frozen=True)
class SignalNames:
    """The asset names each signal of ONE case gives it, a device its source names by id under its own name."""

    #: Signal id -> its names, folded.
    names: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    #: The folded name of each device an id decided -> its inventory asset.
    asset_ids: Mapping[str, str] = field(default_factory=dict)
    #: The folded name of such a device -> its other names no other device of the case answers to.
    aliases: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    #: The folded names of the devices whose id the inventory does not hold: never settled on an asset of that name.
    unknown: frozenset[str] = frozenset()

    def of(self, signal: Any) -> tuple[str, ...]:
        """The names of *signal*."""
        return self.names.get(_ref(signal), ())

    def every(self) -> list[str]:
        """Every name of the case, each once, in the order of its signals."""
        return list(dict.fromkeys(n for names in self.names.values() for n in names))

    def asset_of(self, signal: Any) -> str | None:
        """The inventory asset of the device of *signal*, ``None`` when no id decided it."""
        return next((self.asset_ids[n] for n in self.of(signal) if n in self.asset_ids), None)

    def routing(self) -> dict[str, Any]:
        """What ``ctem_case_owner.route_case`` takes beside the names: nothing when no signal carries a device id."""
        known = {"pinned": self.asset_ids} if self.asset_ids else {}
        return {**known, "unknown": self.unknown} if self.unknown else known

    def issues(self) -> list[dict[str, Any]]:
        """One open issue row per signal that names an asset, as ``ctem_case_versions.affected_assets`` reads them."""
        return [
            {
                "assets": list(names),
                "asset_ids": {n: self.asset_ids[n] for n in names if n in self.asset_ids},
                "asset_aliases": {n: list(self.aliases[n]) for n in names if n in self.aliases},
                "open": True,
            }
            for names in self.names.values()
            if names
        ]


def name_signals(given: Mapping[str, tuple[Sequence[str], str]], devices: Mapping[str, DeviceAsset]) -> SignalNames:
    """The names of a case's signals (pure): *given* maps a signal id to its names and its device id.

    A device an id decided keeps the first name its signals give it, told apart when another device shares it.
    """
    from app.services.ctem_case_assets import asset_key
    from app.services.ctem_primary_assets import is_opaque_identifier

    pins = {s: devices[device] for s, (names, device) in given.items() if names and device in devices}
    named: dict[str, list[str]] = {}
    first: dict[str, tuple[str, Sequence[str]]] = {}
    for signal_id, asset in pins.items():
        named.setdefault(asset.id, []).extend(asset_key(n) for n in given[signal_id][0])
    for asset in pins.values():
        readable = [n for n in named[asset.id] if not is_opaque_identifier(n)]
        first[asset.id] = (readable[0] if readable else asset.name, ())
    unknown = {asset_key(n) for s, (names, device) in given.items() if device and s not in pins for n in names}
    labels = {i: asset_key(name) for i, name in label_assets(first, pinned=set(first), apart=unknown).items()}
    others = {asset_key(n) for s, (names, _device) in given.items() if s not in pins for n in names}
    aliases: dict[str, tuple[str, ...]] = {}
    for asset_id, names in named.items():
        elsewhere = others.union(*(n for i, n in named.items() if i != asset_id))
        if own := tuple(n for n in dict.fromkeys(names) if n != labels[asset_id] and n not in elsewhere):
            aliases[labels[asset_id]] = own
    return SignalNames(
        {s: (labels[pins[s].id],) if s in pins else tuple(names) for s, (names, _device) in given.items()},
        {label: asset_id for asset_id, label in labels.items()},
        aliases,
        frozenset(unknown),
    )


async def signal_names(
    db: AsyncSession,
    organization_id: uuid.UUID | None,
    signals: Iterable[Any],
    *,
    strict: bool = False,
    names_of: Callable[[Any], Sequence[str]] | None = None,
) -> SignalNames:
    """:func:`name_signals` of the *signals* of one case (*names_of* each, ``ctem_case_owner.case_signal_asset_names``).

    An inventory that cannot be read leaves every name as given; *strict* raises instead, for a caller that closes.
    """
    from app.services.ctem_case_owner import case_signal_asset_names

    names_of = names_of or case_signal_asset_names
    given = {_ref(s): (tuple(names_of(s)), device_of(s)) for s in signals}
    wanted = {device for names, device in given.values() if names and device}
    devices: dict[str, DeviceAsset] = {}
    if wanted and organization_id is not None:
        try:
            async with db.begin_nested():
                devices = await assets_by_device(db, organization_id, wanted)
        except Exception:  # the inventory never breaks a case read
            if strict:
                raise
            logger.info("CTEM case signal devices unavailable", exc_info=True)
            return SignalNames({s: tuple(names) for s, (names, _device) in given.items()})
    return name_signals(given, devices)


__all__ = [
    "DeviceAsset",
    "SignalNames",
    "assets_by_device",
    "device_id_of",
    "device_of",
    "label_assets",
    "name_signals",
    "plain_name",
    "signal_names",
]
