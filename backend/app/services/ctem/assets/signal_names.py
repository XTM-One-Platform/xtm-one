# SPDX-License-Identifier: Apache-2.0

"""The names a signal gives its devices."""

from __future__ import annotations

import logging
import uuid
from collections.abc import Callable, Iterable, Mapping, Sequence
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.services.ctem.assets import case_signal_devices as ctem_case_signal_devices

logger = logging.getLogger(__name__)


async def signal_names(
    db: AsyncSession,
    organization_id: uuid.UUID | None,
    signals: Iterable[Any],
    *,
    strict: bool = False,
    names_of: Callable[[Any], Sequence[str]] | None = None,
    former: bool = False,
) -> ctem_case_signal_devices.SignalNames:
    """:func:`name_signals` of the *signals* of one case (*names_of* each, ``signal_assets.case_signal_asset_names``).

    An inventory that cannot be read leaves every name as given; *strict* raises instead, for a caller that closes.
    *former* (#6773) also reads the names of the computers renamed since, for a caller that compares its rows with the
    case page's.
    """
    from app.services.ctem.assets.signal_assets import case_signal_asset_names

    names_of = names_of or case_signal_asset_names
    given = {
        ctem_case_signal_devices._ref(s): (tuple(names_of(s)), ctem_case_signal_devices.device_of(s)) for s in signals
    }
    wanted = {device for names, device in given.values() if names and device}
    devices: dict[str, ctem_case_signal_devices.DeviceAsset] = {}
    renamed: dict[str, ctem_case_signal_devices.DeviceAsset] = {}
    if (wanted or former) and organization_id is not None:
        try:
            async with db.begin_nested():
                if wanted:
                    devices = await ctem_case_signal_devices.assets_by_device(db, organization_id, wanted)
                if former:
                    renamed = await _renamed(db, organization_id, given, devices, strict=strict)
        except Exception:  # the inventory never breaks a case read
            if strict:
                raise
            logger.info("CTEM case signal devices unavailable", exc_info=True)
            return ctem_case_signal_devices.SignalNames({s: tuple(names) for s, (names, _device) in given.items()})
    return ctem_case_signal_devices.name_signals(given, devices, renamed)


async def _renamed(
    db: AsyncSession,
    organization_id: uuid.UUID,
    given: Mapping[str, tuple[Sequence[str], str]],
    devices: Mapping[str, ctem_case_signal_devices.DeviceAsset],
    *,
    strict: bool,
) -> dict[str, ctem_case_signal_devices.DeviceAsset]:
    """Per folded name that leads to a computer renamed since, its asset, by the rules of the case page (#6773).

    The names of ``ctem_case_assets.matches_of_names``; one that is ambiguous is settled as the page settles it
    (``ambiguous_names.settle_ambiguous``), never when a device the inventory does not hold gives it.
    """
    from app.services.ctem.assets.ambiguous_names import settle_ambiguous
    from app.services.ctem.assets.asset_keys import asset_key
    from app.services.ctem.assets.case_assets import matches_of_names

    named = {asset_key(n) for names, device in given.values() if device not in devices for n in names}
    found = await matches_of_names(db, organization_id, named, shown_first=True, strict=strict) if named else {}
    certain = {k: (str(rows[0][0]), str(rows[0][1])) for k, rows in found.items() if len(rows) == 1}
    renamed = {asset_id for key, (asset_id, name) in certain.items() if key != asset_key(name)}
    if not renamed:
        return {}
    unknown = {asset_key(n) for names, device in given.values() if device and device not in devices for n in names}
    several = {k: [(str(r[0]), str(r[1])) for r in rows] for k, rows in found.items() if len(rows) > 1}
    held = certain | {f"id:{asset.id}": (asset.id, asset.name) for asset in devices.values()}
    settled = settle_ambiguous([*held, *several], held, {k: v for k, v in several.items() if k not in unknown})
    return {
        k: ctem_case_signal_devices.DeviceAsset(*hit) for k, hit in (certain | settled).items() if hit[0] in renamed
    }
