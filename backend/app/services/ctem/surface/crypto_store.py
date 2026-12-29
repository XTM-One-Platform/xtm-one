# SPDX-License-Identifier: Apache-2.0

"""The cryptographic inventories stored per asset, and their drift signal (#3976, slice 3b).

A discovery source that completed a read hands its components here
(:func:`store_inventory`): they replace, per asset ref, what that source stored
before (``ctem_crypto_inventories``), and a complete read also clears the asset
refs of that source it no longer reports (a decommissioned host, an output no
longer emitted, an integration taken off the source), so a component that is
gone never stays in the readiness roll-up. An asset ref the source read for the first
time is a baseline and raises nothing. On an asset ref it read before, a
quantum-vulnerable component that was not there is a drift
(``ctem_crypto_inventory.new_vulnerable``), recorded as one ``new_exposure``
signal when the asset is business-critical (``ctem_crypto_inventory.
business_critical`` on the declared asset the ref matches). A failed or cut
read never reaches this module, so it never erases an inventory.

The post-quantum readiness roll-up reads the stored components back with
:func:`load_components`, by host key, and joins them to the asset's readiness
group. Rules only, no model call; nothing is written to a source.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Iterable
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.ctem.surface import crypto_inventory as inventory
from app.services.ctem.surface.crypto_inventory import CryptoComponent

logger = logging.getLogger(__name__)

#: The trigger path of a drift signal.
DRIFT_PATH = "new_exposure"
#: Components a drift signal names at most (its evidence stays under the signal's size limit).
DRIFT_CAP = 20
#: Inventory rows read back per roll-up at most.
READ_CAP = 5000


def by_asset(components: Iterable[CryptoComponent | None]) -> dict[str, list[CryptoComponent]]:
    """The components grouped by asset ref, repeats dropped (pure)."""
    out: dict[str, list[CryptoComponent]] = {}
    for item in inventory.unique(components):
        out.setdefault(item.asset_ref, []).append(item)
    return out


def drift_key(source: str, asset_ref: str) -> str:
    """The dedupe key of the drift signal of one asset: ``new_exposure:<source>:<asset>:cbom_drift``."""
    return f"{DRIFT_PATH}:{source}:{asset_ref}:{inventory.DRIFT_DETAIL}"[:200]


def drifts(
    previous: dict[str, list[str]], current: dict[str, list[CryptoComponent]], critical: Any
) -> dict[str, list[CryptoComponent]]:
    """The new quantum-vulnerable components per asset ref read before whose asset is business-critical (pure).

    *previous*: asset ref to the component keys stored; an asset ref missing from it is a baseline.
    *critical*: asset ref to whether its asset is business-critical (a callable).
    """
    out: dict[str, list[CryptoComponent]] = {}
    for ref, items in sorted(current.items()):
        if ref not in previous or not critical(ref):
            continue
        found = inventory.new_vulnerable(previous[ref], items)
        if found:
            out[ref] = found
    return out


async def _critical_lookup(db: AsyncSession, organization_id: uuid.UUID) -> Any:
    """A callable: asset ref to whether the declared asset it matches is business-critical."""
    from app.services.ctem.cases.observed_hosts import declared_hosts, declared_match
    from app.services.organization import profile as org_context

    _row, profile = await org_context.current_profile(db, organization_id)
    declared = declared_hosts(profile)

    def critical(ref: str) -> bool:
        return inventory.business_critical(declared_match(declared, ref)[0])

    return critical


async def store_inventory(
    db: AsyncSession,
    organization_id: uuid.UUID,
    source: str,
    components: Iterable[CryptoComponent | None],
    *,
    now: datetime | None = None,
    critical: Any = None,
    complete: bool = True,
) -> dict[str, int]:
    """Replace *source*'s stored inventory of each asset ref it read; record the drifts. The caller commits.

    *complete*: the components are every asset *source* reports for the organization (every
    integration of the source read without error); the stored refs absent from them are then
    deleted, an empty read included. A partial read only replaces the refs it carries.
    """
    from app.models.ctem_crypto_inventory import CtemCryptoInventory
    from app.services.ctem.cases import signal_record
    from app.services.ctem.signals import signals as ctem_signals

    at = now or datetime.now(UTC)
    current = by_asset(components)
    counts = {
        "assets": len(current),
        "components": sum(len(v) for v in current.values()),
        "drifts": 0,
        "cleared": 0,
    }
    if complete:
        stale = delete(CtemCryptoInventory).where(
            CtemCryptoInventory.organization_id == organization_id,
            CtemCryptoInventory.source == source,
        )
        if current:
            stale = stale.where(CtemCryptoInventory.asset_ref.not_in(list(current)))
        counts["cleared"] = int(getattr(await db.execute(stale), "rowcount", 0) or 0)
    if not current:
        return counts
    rows = {
        row.asset_ref: row
        for row in (
            await db.execute(
                select(CtemCryptoInventory).where(
                    CtemCryptoInventory.organization_id == organization_id,
                    CtemCryptoInventory.source == source,
                    CtemCryptoInventory.asset_ref.in_(list(current)),
                )
            )
        )
        .scalars()
        .all()
    }
    previous = {
        ref: [c.key for c in (CryptoComponent.from_dict(d) for d in row.components or []) if c is not None]
        for ref, row in rows.items()
    }
    found = drifts(previous, current, critical or await _critical_lookup(db, organization_id))
    for ref, items in current.items():
        data = [c.as_dict() for c in items]
        row = rows.get(ref)
        if row is None:
            db.add(
                CtemCryptoInventory(
                    organization_id=organization_id, source=source, asset_ref=ref, components=data, read_at=at
                )
            )
        else:
            row.components = data
            row.read_at = at
    for ref, items in found.items():
        await signal_record.record_signal(
            db,
            organization_id=organization_id,
            signal=ctem_signals.SignalInput(
                trigger_path=DRIFT_PATH,
                source_provider=source,
                subject_kind="asset",
                subject_ref=ref,
                lens="outside",
                subject_label=f"{ref}: new quantum-vulnerable cryptography",
                observed_at=at,
                evidence={
                    **inventory.drift_evidence(ref, items, cap=DRIFT_CAP),
                    "reason": "new quantum-vulnerable cryptography on a business-critical asset",
                    ctem_signals.SOURCE_KEY_EVIDENCE: f"{source}:cbom",
                },
                dedupe_key=drift_key(source, ref),
            ),
            recorded_via="listener",
            recorded_by=ctem_signals.SYSTEM_ACTOR,
            now=at,
        )
        counts["drifts"] += 1
    return counts


async def load_components(db: AsyncSession, organization_id: uuid.UUID) -> dict[str, list[CryptoComponent]]:
    """Every stored component of *organization_id*, by the host key of its asset ref (every source merged)."""
    from app.models.ctem_crypto_inventory import CtemCryptoInventory
    from app.services.ctem.cases.observed_hosts import host_key

    rows = (
        await db.execute(
            select(CtemCryptoInventory.asset_ref, CtemCryptoInventory.components)
            .where(CtemCryptoInventory.organization_id == organization_id)
            .order_by(CtemCryptoInventory.read_at.desc())
            .limit(READ_CAP)
        )
    ).all()
    out: dict[str, list[CryptoComponent]] = {}
    for ref, data in rows:
        key = host_key(ref) or ref
        items = [c for c in (CryptoComponent.from_dict(d) for d in data or [] if isinstance(d, dict)) if c]
        if items:
            out.setdefault(key, []).extend(items)
    return out


#: Components the asset page lists at most (the quantum-vulnerable first).
ASSET_CAP = 200
#: The asset identifier kinds a source names an asset by in its crypto inventory.
ASSET_REF_KINDS: tuple[str, ...] = ("fqdn", "hostname", "ip", "cloud_resource_id")


def asset_refs(name: object, records: Iterable[Any]) -> list[str]:
    """The host keys an asset answers to: its name and its records' FQDN, host name, address and cloud id (pure)."""
    from app.services.ctem.cases.observed_hosts import host_key

    values: list[object] = [name]
    for record in records:
        identifiers = getattr(record, "identifiers", None)
        if identifiers is None and isinstance(record, dict):
            identifiers = record.get("identifiers")
        if not isinstance(identifiers, dict):
            continue
        for kind in ASSET_REF_KINDS:
            value = identifiers.get(kind)
            values.extend(value if isinstance(value, list) else [value])
    return sorted({key for key in (host_key(v) for v in values if v) if key})


def _order(item: dict[str, Any]) -> tuple[int, str, str]:
    rank = {inventory.QV_YES: 0, inventory.QV_UNKNOWN: 1, inventory.QV_NO: 2}
    return rank.get(str(item.get("quantum_vulnerable")), 1), str(item.get("kind")), str(item.get("name")).lower()


def asset_view(rows: Iterable[tuple[str, list[dict[str, Any]] | None, datetime | None]]) -> dict[str, Any]:
    """The stored components of one asset, every source merged, as the asset page lists them (pure).

    *rows*: ``(source, components, read_at)``. Repeats across sources stay apart (each source is shown);
    the quantum-vulnerable components come first, then by kind and name, cut at :data:`ASSET_CAP`.
    """
    items: list[dict[str, Any]] = []
    for source, data, read_at in rows:
        for raw in data or []:
            found = CryptoComponent.from_dict(raw) if isinstance(raw, dict) else None
            if found is None:
                continue
            items.append(
                {
                    **found.as_dict(),
                    "source": found.source or source,
                    "read_at": read_at.isoformat() if read_at else None,
                }
            )
    items.sort(key=_order)
    counts = inventory.counts([c for c in (CryptoComponent.from_dict(i) for i in items) if c])
    return {"items": items[:ASSET_CAP], "total": len(items), "counts": counts}


async def components_for_asset(
    db: AsyncSession, organization_id: uuid.UUID, name: object, records: Iterable[Any]
) -> dict[str, Any]:
    """The stored crypto components of one inventory asset, matched on its host keys (#3976 slice 5)."""
    return await _view_for_refs(db, organization_id, asset_refs(name, records))


#: Host keys a case read matches at most (its assets and the hosts its evidence named).
CASE_REF_CAP = 500


def case_refs(names: Iterable[object]) -> list[str]:
    """The host keys of a case's asset names, each once, cut at :data:`CASE_REF_CAP` (pure)."""
    from app.services.ctem.cases.observed_hosts import host_key

    return sorted({key for key in (host_key(n) for n in names if n) if key})[:CASE_REF_CAP]


async def components_for_case(
    db: AsyncSession, organization_id: uuid.UUID | None, names: Iterable[object]
) -> dict[str, Any] | None:
    """The stored crypto components of a post-quantum case's assets (#3976 slice 5b).

    *names*: the case's asset names and the hosts its evidence named. The components are
    matched on their host keys, every source merged, the quantum-vulnerable first, as the
    asset page lists them; each component names its asset. An unreadable store answers
    ``None``, so the case still reads.
    """
    if organization_id is None:
        return asset_view([])
    try:
        return await _view_for_refs(db, organization_id, case_refs(names))
    except Exception:
        logger.info("CTEM crypto: case components unreadable", exc_info=True)
        return None


async def _view_for_refs(db: AsyncSession, organization_id: uuid.UUID, refs: list[str]) -> dict[str, Any]:
    from sqlalchemy import func

    from app.models.ctem_crypto_inventory import CtemCryptoInventory

    if not refs:
        return asset_view([])
    rows = (
        await db.execute(
            select(CtemCryptoInventory.source, CtemCryptoInventory.components, CtemCryptoInventory.read_at)
            .where(
                CtemCryptoInventory.organization_id == organization_id,
                func.lower(CtemCryptoInventory.asset_ref).in_(refs),
            )
            .order_by(CtemCryptoInventory.source)
        )
    ).all()
    return asset_view((s, c, r) for s, c, r in rows)
