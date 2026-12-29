# SPDX-License-Identifier: Apache-2.0

"""The flaw a patch case is about and its newest readings."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any, NamedTuple

from app.services.ctem.assets import product_keys as ctem_product_keys

#: The most asset ids a version row carries; the rest are counted in ``more_asset_ids``.
MAX_ROW_ASSET_IDS = 20


class CaseFlaw(NamedTuple):
    """What the sources state on the flaws of a case, beside its fixes (#6750)."""

    #: The affected ranges, ``(Software name, version)``, ``()`` unless every flaw of the case states some.
    ranges: tuple[tuple[str, str], ...] = ()
    #: Whether the fix is the version an upgrade asks for: any later one meets it.
    upgrade: bool = False


NO_FLAW = CaseFlaw()


def reading_time(value: Any) -> str | None:
    if value is None:
        return None
    return value.isoformat() if hasattr(value, "isoformat") else str(value)


def newest_readings(rows: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Per asset and product, only the rows of its newest inventory reading (pure, #3885 point 3).

    Two sources may report the same product on one asset at different versions (one synced
    after an upgrade, one before): the newest ``last_seen`` wins, whichever source it is. A
    row without a date counts only when no dated row reads that product on that asset.
    """
    newest: dict[tuple[str, str, str], str] = {}
    kept: list[tuple[Mapping[str, Any], tuple[str, str, str], str | None]] = []
    for row in rows:
        seen = reading_time(row.get("last_seen"))
        key = (
            str(row.get("asset_id") or row.get("name") or ""),
            ctem_product_keys.folded_key(row.get("vendor")),
            ctem_product_keys.folded_key(row.get("product")),
        )
        kept.append((row, key, seen))
        if seen and seen > newest.get(key, ""):
            newest[key] = seen
    return [dict(row) for row, key, seen in kept if (top := newest.get(key)) is None or seen == top]
