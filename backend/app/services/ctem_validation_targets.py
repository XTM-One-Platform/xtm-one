# SPDX-License-Identifier: Apache-2.0
"""A validation gate names only the case's own assets as its targets (#5760, #6172, ``dev-docs/ctem-cases.md``).

A validation decision (``ctem.validation.non_readonly``, keys ``ctem:validation:`` and
``ctem:f2:validate:``) says which assets it runs on: the payload's ``targets`` /
``target_assets`` / ``asset_ids`` and the same fields on each option. A target that is
not an asset of the case asks a person about a host the case does not hold: the write is
refused with what to do instead (bring the asset into the case first, or open or join the
case of that asset).

The case's assets are the rows ``get_ctem_case`` serves as ``assets`` and ``validation_scopes``
counts (#6172): the case read as the gate's reader sees it (``ctem_cases_view.hydrate``: the
issue rows' assets, then the hosts its validations attached), resolved with
``ctem_case_assets.resolve_case_rows`` (a name two inventory assets carry resolves by the device id
its member signal carries, #5987). A target matches a row by its name or aliases (folded), its
inventory ``asset_id``, or any ``source_ids[].external_id`` (an OpenAEV or OpenCTI id). A row the
inventory could not resolve never makes an id refused: an unmatched id is let through while one is
left. A gate naming no target, a case whose assets cannot be read (no reader, a read that fails), and
a case with no asset at all (a broad scope, #3030) are never refused here. No setting.
"""

from __future__ import annotations

import logging
import re
import uuid
from collections.abc import Iterable, Mapping, Sequence
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

GATE = "ctem.validation.non_readonly"
#: The payload and option fields a validation gate names its targets in.
TARGET_FIELDS: tuple[str, ...] = ("targets", "target_assets", "asset_ids")
#: How many outside targets the refusal names.
_NAMED_MAX = 5
#: How many case assets the refusal lists with their ids.
_HELD_MAX = 20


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


def asset_ids(asset: Mapping[str, Any]) -> list[str]:
    """The ids a case asset row answers to: its inventory ``asset_id``, then each source's ``external_id`` (pure)."""
    ids = [str(asset.get("asset_id") or "").strip()]
    ids += [str(s.get("external_id") or "").strip() for s in asset.get("source_ids") or () if isinstance(s, Mapping)]
    return list(dict.fromkeys(i for i in ids if i))


def _asset_names(asset: Mapping[str, Any]) -> list[str]:
    """Every name a case asset row answers to, the one it shares with another device of the case included (#6688)."""
    from app.services.ctem_case_signal_devices import plain_name

    name = str(asset.get("name") or "")
    shared = plain_name(name, str(asset.get("asset_id") or ""))
    return [str(n) for n in (name, shared, *(asset.get("aliases") or ()), asset.get("matched")) if n]


#: A target written as an id (a UUID, a hex machine id), never a host name.
_ID = re.compile(r"^[0-9a-f-]{16,}$", re.IGNORECASE)


def _is_id(text: str) -> bool:
    return bool(_ID.match(text.strip()))


def outside_targets(targets: Iterable[str], assets: Iterable[Mapping[str, Any]]) -> list[str]:
    """The *targets* that match no case asset row by name (folded) or by id (pure, #6172).

    While a row is unresolved (no inventory ``asset_id``), a target that is an id is let through:
    the guard cannot say that id is not the unresolved asset's.
    """
    from app.services.ctem_case_assets import asset_key

    rows = [a for a in assets if isinstance(a, Mapping)]
    names = {asset_key(n) for a in rows for n in _asset_names(a)} - {""}
    ids = {i.lower() for a in rows for i in asset_ids(a)}
    unresolved = any(not a.get("asset_id") for a in rows)
    return [
        t
        for t in targets
        if asset_key(t) not in names and t.strip().lower() not in ids and not (unresolved and _is_id(t))
    ]


def _held_line(asset: Mapping[str, Any]) -> str:
    name = str(asset.get("name") or "unnamed")
    if not asset.get("asset_id"):
        return f"{name} (not resolved in the inventory: an id is not checked against it)"
    return f"{name} ({', '.join(asset_ids(asset))})"


def refusal(outside: list[str], assets: Sequence[Mapping[str, Any]]) -> str:
    """The message a refused validation gate write answers: each case asset with its resolved ids (pure)."""
    named = ", ".join(outside[:_NAMED_MAX]) + (
        f" and {len(outside) - _NAMED_MAX} more" if len(outside) > _NAMED_MAX else ""
    )
    held = "; ".join(_held_line(a) for a in assets[:_HELD_MAX]) or "none read"
    if len(assets) > _HELD_MAX:
        held += f"; and {len(assets) - _HELD_MAX} more"
    return (
        f"this validation gate targets assets that are not assets of its case: {named}. "
        f"The case holds {len(assets)} asset(s), as get_ctem_case lists them: {held}. "
        "A target matches a case asset by its name, its inventory asset_id or a source_ids external_id. "
        "Bring each asset into the case first (record it as a side finding of the case, so its signal joins it), "
        "or open or join the case of that asset and file its validation there; then file this gate again with the "
        "case's assets only. Nothing was written"
    )


async def case_assets(db: AsyncSession, case_id: uuid.UUID, reader: object = None) -> list[dict[str, Any]] | None:
    """The case's asset rows as ``get_ctem_case`` serves them to *reader*, resolved, or ``None`` (#6172).

    ``None`` when there is no reader, the case or its view cannot be read, or the reader sees none of it.
    """
    from app.models.ctem_case import CtemCase
    from app.models.user import User
    from app.services import ctem_cases_store as store
    from app.services import ctem_cases_view as view_of
    from app.services.ctem_case_assets import resolve_case_rows
    from app.services.ctem_verticals import normalize_vertical

    try:
        user_id = uuid.UUID(str(reader))
    except ValueError:
        return None
    try:
        async with db.begin_nested():
            stored = await db.get(CtemCase, case_id)
            if stored is None:
                return None
            found = await store.get_case(db, case_id, organization_id=stored.organization_id)
            if found is None:
                return None
            case, rows, events = found
            user = await db.get(User, user_id)
            vertical = normalize_vertical(getattr(user, "ctem_vertical", None))
            members = [f"{r.source}:{r.external_id}" for r in rows]
            view = await view_of.viewer_view(db, str(user_id), vertical, members=members)
            rendered = view_of.hydrate(case, rows, events, view)
    except Exception:  # a read that fails never refuses the gate
        logger.info("CTEM validation targets: case %s unreadable", case_id, exc_info=True)
        return None
    if rendered is None:
        return None
    # Copies: a cached view is never changed in place.
    assets = [dict(a) for a in rendered.get("assets") or () if isinstance(a, Mapping)]
    await resolve_case_rows(db, case, assets)
    return assets


async def refuse_targets_outside_case(
    db: AsyncSession, correlation_key: object, payload: object, ask: object, reader: object = None
) -> None:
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
    held = await case_assets(db, case_id, reader)
    if not held:
        return
    outside = outside_targets(targets, held)
    if outside:
        raise ValueError(refusal(outside, held))


__all__ = [
    "GATE",
    "TARGET_FIELDS",
    "asset_ids",
    "case_assets",
    "named_targets",
    "outside_targets",
    "refusal",
    "refuse_targets_outside_case",
]
