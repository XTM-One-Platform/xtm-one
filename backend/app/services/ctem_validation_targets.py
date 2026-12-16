# SPDX-License-Identifier: Apache-2.0
"""A validation gate names only the case's own assets as its targets (#5760, ``dev-docs/ctem-cases.md``).

A validation decision (``ctem.validation.non_readonly``, keys ``ctem:validation:`` and
``ctem:f2:validate:``) says which assets it runs on: the payload's ``targets`` /
``target_assets`` / ``asset_ids`` and the same fields on each option. A target that is
not an asset of the case asks a person about a host the case does not hold: the write is
refused with what to do instead (bring the asset into the case first, or open or join the
case of that asset). The case's assets are the names its member signals give it
(``ctem_case_owner.case_signal_asset_names``), the assets its validations attached, and
their inventory ids. A gate naming no target, a case whose assets cannot be read, and a
case with no asset at all (a broad scope, #3030) are never refused here. No setting.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Iterable, Mapping

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

GATE = "ctem.validation.non_readonly"
#: The payload and option fields a validation gate names its targets in.
TARGET_FIELDS: tuple[str, ...] = ("targets", "target_assets", "asset_ids")
#: How many outside targets the refusal names.
_NAMED_MAX = 5


def _values(raw: object) -> list[str]:
    items = raw if isinstance(raw, list | tuple) else [raw] if isinstance(raw, str) else []
    out: list[str] = []
    for item in items:
        if isinstance(item, Mapping):
            item = item.get("name") or item.get("asset_id") or item.get("id")
        text = str(item or "").strip()
        if text:
            out.append(text)
    return out


def named_targets(payload: object, ask: object) -> list[str]:
    """Every target a validation gate names in its payload and its options, in order, once (pure)."""
    found: list[str] = []
    for holder in (payload, *(ask.get("options") or [] if isinstance(ask, Mapping) else [])):
        if isinstance(holder, Mapping):
            for field in TARGET_FIELDS:
                found.extend(_values(holder.get(field)))
    return list(dict.fromkeys(found))


def outside_targets(targets: Iterable[str], case_names: Iterable[str], case_ids: Iterable[str]) -> list[str]:
    """The *targets* that are neither a case asset name (folded) nor a case asset id (pure)."""
    from app.services.ctem_case_assets import asset_key

    names = {asset_key(n) for n in case_names} - {""}
    ids = {str(i).strip().lower() for i in case_ids} - {""}
    return [t for t in targets if asset_key(t) not in names and t.strip().lower() not in ids]


def refusal(outside: list[str], case_names: list[str]) -> str:
    """The message a refused validation gate write answers (pure)."""
    named = ", ".join(outside[:_NAMED_MAX]) + (
        f" and {len(outside) - _NAMED_MAX} more" if len(outside) > _NAMED_MAX else ""
    )
    held = ", ".join(case_names[:_NAMED_MAX]) or "none read"
    return (
        f"this validation gate targets assets that are not assets of its case: {named}. The case holds: {held}. "
        "Bring each asset into the case first (record it as a side finding of the case, so its signal joins it), "
        "or open or join the case of that asset and file its validation there; then file this gate again with the "
        "case's assets only. Nothing was written"
    )


async def case_assets(db: AsyncSession, case_id: uuid.UUID) -> tuple[list[str], list[str]] | None:
    """The case's asset names and inventory ids, or ``None`` when the case or its members cannot be read."""
    from app.models.ctem_case import CtemCase
    from app.models.ctem_signal import CtemSignal
    from app.services.ctem_case_assets import attached_assets, resolve_names
    from app.services.ctem_case_owner import case_signal_asset_names

    try:
        async with db.begin_nested():
            case = await db.get(CtemCase, case_id)
            if case is None:
                return None
            signals = list((await db.execute(select(CtemSignal).where(CtemSignal.case_id == case_id))).scalars())
    except Exception:  # a read that fails never refuses the gate
        logger.info("CTEM validation targets: case %s unreadable", case_id, exc_info=True)
        return None
    names = [n for s in signals for n in case_signal_asset_names(s)]
    attached = attached_assets(getattr(case, "validations", None))
    names += [str(a.get("name") or "") for a in attached]
    ids = [str(a.get("asset_id") or "") for a in attached]
    names = list(dict.fromkeys(n for n in names if n.strip()))
    resolved = await resolve_names(db, getattr(case, "organization_id", None), names) if names else None
    ids += [str(r.get("asset_id") or "") for r in (resolved or {}).values()]
    ids += [
        str(s.get("id") or "")
        for r in (resolved or {}).values()
        for s in r.get("source_ids") or []
        if isinstance(s, Mapping)
    ]
    return names, list(dict.fromkeys(i for i in ids if i))


async def refuse_targets_outside_case(db: AsyncSession, correlation_key: object, payload: object, ask: object) -> None:
    """``ValueError`` when a validation gate of a case names a target that is not an asset of the case."""
    from app.services.ctem_gate_order import gate_of

    found = gate_of(correlation_key)
    if found is None or found[0] != GATE:
        return
    targets = named_targets(payload, ask)
    if not targets:
        return
    try:
        case_id = uuid.UUID(found[1])
    except ValueError:
        return
    held = await case_assets(db, case_id)
    if held is None or not held[0]:
        return
    outside = outside_targets(targets, *held)
    if outside:
        raise ValueError(refusal(outside, held[0]))


__all__ = [
    "GATE",
    "TARGET_FIELDS",
    "case_assets",
    "named_targets",
    "outside_targets",
    "refusal",
    "refuse_targets_outside_case",
]
