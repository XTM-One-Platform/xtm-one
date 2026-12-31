# SPDX-License-Identifier: Apache-2.0

"""What a signal source produces, in the words its page shows (#7468).

Two groups: the signals, one item per trigger path unless the provider declares a better word with its source
(``SignalSource.produces``), and the inventory its catalog says it feeds. One read serves the source page, the
Sources list, the Add source dialog and the filter: no list of providers anywhere else.

An item is a word for a reader. It never decides a trigger path, nor the kind a finding is stored under
(``exposure_findings.stored_kind``).
"""

from __future__ import annotations

from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.ctem.signals.signal_sources import CRYPTO_READERS
from app.services.ctem.signals.source_paths import PATH_SOURCES
from app.services.inventory.source_catalog import inventory_source

#: The item of a trigger path, when the source declares none.
PATH_ITEMS: dict[str, str] = {
    "new_vulnerability": "vulnerability",
    "relevant_threat": "threat",
    "code_flaw": "code_flaw",
    "proven_exploitable": "attack_path",
    "new_exposure": "exposure",
    "stale_asset": "stale_asset",
    "surface_drift": "exposure",
    "mitigation_regression": "failed_control",
    "control_decay": "outdated_evidence",
    "credential_leak": "secret",
    "third_party_event": "third_party_event",
    "blind_spot": "coverage_gap",
}
#: Every signal item, in the order a page shows them.
SIGNAL_ITEMS: tuple[str, ...] = (
    "vulnerability",
    "threat",
    "code_flaw",
    "misconfiguration",
    "exposure",
    "attack_path",
    "secret",
    "leaked_account",
    "risky_account",
    "stale_asset",
    "failed_control",
    "outdated_evidence",
    "coverage_gap",
    "third_party_event",
)
#: Every inventory item, in the order a page shows them.
INVENTORY_ITEMS: tuple[str, ...] = ("assets", "software", "cryptography")
ITEMS: tuple[str, ...] = (*SIGNAL_ITEMS, *INVENTORY_ITEMS)

#: The path the read of a provider's cryptography is switched with (``crypto_sync.TRIGGER_PATH``).
_CRYPTO_PATH = "new_vulnerability"
#: The filters that leave the software out of an assets sync.
_SKIP_SOFTWARE = ("skip_software", "skip_dependencies")


def item_of(provider: str, path: str) -> str:
    """The item *provider* produces on *path*: what it declares, else the item of the path (pure)."""
    declared = next((s.produces for s in PATH_SOURCES.get(path, ()) if s.provider == provider and s.produces), "")
    return declared or PATH_ITEMS[path]


def provider_paths(provider: str) -> tuple[str, ...]:
    """The trigger paths *provider* can feed (pure)."""
    return tuple(path for path, sources in PATH_SOURCES.items() if any(s.provider == provider for s in sources))


def inventory_items(provider: str) -> list[str]:
    """The inventory items *provider* can feed, off the inventory source catalog and the declared readers (pure)."""
    source = inventory_source(provider)
    found: set[str] = set()
    if source is not None and "assets" in source.sections:
        found.add("assets")
    if source is not None and (source.writes_software or "software" in source.sections):
        found.add("software")
    if provider in CRYPTO_READERS:
        found.add("cryptography")
    return [item for item in INVENTORY_ITEMS if item in found]


def provider_items(provider: str) -> list[str]:
    """Every item *provider* can produce, signals first (pure)."""
    signals = {item_of(provider, path) for path in provider_paths(provider)}
    return [*(item for item in SIGNAL_ITEMS if item in signals), *inventory_items(provider)]


@dataclass(frozen=True)
class InventoryFeeds:
    """The sources an enabled inventory sync reads today, for the assets and for the software."""

    assets: frozenset[str] = frozenset()
    software: frozenset[str] = frozenset()


def feeds_of(syncs: Iterable[tuple[str, str, Mapping[str, Any] | None]]) -> InventoryFeeds:
    """What the enabled inbound syncs ``(source, section, filters)`` feed (pure)."""
    assets: set[str] = set()
    software: set[str] = set()
    for key, section, filters in syncs:
        source = inventory_source(key)
        if source is None:
            continue
        if section == "software":
            software.add(source.key)
        elif section == "assets":
            assets.add(source.key)
            skipped = any(str((filters or {}).get(name) or "").lower() == "true" for name in _SKIP_SOFTWARE)
            if source.writes_software and not skipped:
                software.add(source.key)
    return InventoryFeeds(frozenset(assets), frozenset(software))


async def inventory_feeds(db: AsyncSession) -> InventoryFeeds:
    """What the inventory syncs of the organization feed today."""
    from app.models.organization_profile import OrganizationContextSync as Sync

    rows = await db.execute(
        select(Sync.source, Sync.section, Sync.filters).where(
            Sync.enabled.is_(True), Sync.direction == "inbound", Sync.section.in_(("assets", "software"))
        )
    )
    return feeds_of([(str(r[0]), str(r[1]), r[2]) for r in rows.all()])


def signal_rows(
    provider: str,
    *,
    paths: Collection[str],
    used: Collection[str],
    activity: Mapping[str, Mapping[str, Any]] | None,
) -> list[dict[str, Any]]:
    """The signal items of one source (pure): ``item``, its ``paths``, ``can_feed``, ``on``, ``signals_30d``,
    ``agents_30d`` and ``last_signal_at``.

    *paths*: what it can feed. *used*: what it feeds today. *activity*: its signals of the window per path, ``None``
    when they were not read: a count is then ``None``, never zero. A path it cannot feed but has signals on in the
    window keeps its item, so the items always add up to the signals of the source; ``can_feed`` is then false
    (#7522): nothing turns it on, its signals came another way. ``agents_30d``: how many of them an agent recorded.
    """
    seen = {p for p, row in (activity or {}).items() if p in PATH_ITEMS and int(row.get("signals_30d") or 0)}
    grouped: dict[str, list[str]] = {}
    for path in PATH_ITEMS:
        if path in paths or path in seen:
            grouped.setdefault(item_of(provider, path), []).append(path)
    out = []
    for item in SIGNAL_ITEMS:
        if item not in grouped:
            continue
        mine = grouped[item]
        rows = [(activity or {}).get(path) or {} for path in mine]
        out.append(
            {
                "item": item,
                "paths": mine,
                "can_feed": any(path in paths for path in mine),
                "on": any(path in used for path in mine),
                "signals_30d": None if activity is None else sum(int(r.get("signals_30d") or 0) for r in rows),
                "agents_30d": None if activity is None else sum(int(r.get("agents_30d") or 0) for r in rows),
                "last_signal_at": max(
                    (str(r["last_signal_at"]) for r in rows if r.get("last_signal_at")), default=None
                ),
            }
        )
    return out


def inventory_rows(provider: str, *, used: Collection[str], feeds: InventoryFeeds) -> list[dict[str, Any]]:
    """The inventory items of one source (pure): ``item`` and whether it is fed today (``on``)."""
    # A provider whose cryptography follows no signal path of its own is read as soon as it is added.
    crypto = _CRYPTO_PATH in used or _CRYPTO_PATH not in provider_paths(provider)
    on = {"assets": provider in feeds.assets, "software": provider in feeds.software, "cryptography": crypto}
    return [{"item": item, "on": on[item]} for item in inventory_items(provider)]
