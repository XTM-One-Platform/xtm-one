# SPDX-License-Identifier: Apache-2.0

"""Refusing validation targets outside the case."""

from __future__ import annotations

import logging
import uuid
from collections.abc import Mapping
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.services.ctem.validation import validation_targets as ctem_validation_targets

logger = logging.getLogger(__name__)


async def case_assets(db: AsyncSession, case_id: uuid.UUID, reader: object = None) -> list[dict[str, Any]] | None:
    """The case's asset rows as ``get_ctem_case`` serves them to *reader*, resolved, or ``None`` (#6172).

    ``None`` when there is no reader, the case or its view cannot be read, or the reader sees none of it.
    """
    from app.models.ctem_case import CtemCase
    from app.models.user import User
    from app.services.ctem.assets.case_assets import resolve_case_rows
    from app.services.ctem.cases import cases_store as store
    from app.services.ctem.core.verticals import normalize_vertical
    from app.services.ctem.reporting import cases_view as view_of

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
    from app.services.ctem.cases.open_gates import gate_of

    found = gate_of(correlation_key)
    if found is None or found[0] != ctem_validation_targets.GATE:
        return
    targets = ctem_validation_targets.named_targets(payload, ask)
    if not targets:
        return
    try:
        case_id = uuid.UUID(found[1])
    except ValueError:
        return
    held = await case_assets(db, case_id, reader)
    if not held:
        return
    outside = ctem_validation_targets.outside_targets(targets, held)
    if outside:
        raise ValueError(ctem_validation_targets.refusal(outside, held))
