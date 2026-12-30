# SPDX-License-Identifier: Apache-2.0

"""Completing the ask of a scope card."""

from __future__ import annotations

import logging
import uuid
from collections.abc import Mapping
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.services.ctem.cases import case_asset_retire as ctem_case_asset_retire
from app.services.ctem.reporting import validation_target_checks
from app.services.ctem.validation import missing_scenario, validation_scenario
from app.services.ctem.validation import validation_scope_card as ctem_validation_scope_card
from app.services.ctem.validation import validation_scopes as ctem_validation_scopes
from app.services.ctem.validation import validation_targets as ctem_validation_targets

logger = logging.getLogger(__name__)


async def complete_gate_ask(
    db: AsyncSession, correlation_key: object, ask: Any, *, payload: object = None, user_id: object = None
) -> Any:
    """*ask* of a validation gate completed with the scopes its case serves (#6272).

    Never fails the write: any other key, an atomic or scoped gate, a platform without OpenAEV, a case or
    profile that cannot be read leaves the ask as given.
    """
    if not isinstance(ask, Mapping) or not ask:
        return ask
    case_id = ctem_validation_scope_card._gate_case(correlation_key)
    if case_id is None:
        return ask

    if validation_scenario.is_atomic_gate(payload) or validation_scenario.is_scoped_gate(payload, ask):
        return ask
    # #7339: without OpenAEV nothing runs on any scope: no sample, no re-scope, no suggested run.
    if await missing_scenario.validation_module_absent(db):
        return ask
    from app.models.ctem_case import CtemCase

    try:
        assets = await validation_target_checks.case_assets(db, case_id, user_id)
        if not assets:
            return ask
        async with db.begin_nested():
            case = await db.get(CtemCase, case_id)
            if case is None or not isinstance(getattr(case, "organization_id", None), uuid.UUID):
                return ask
            scopes = await ctem_validation_scopes.for_assets(db, case.organization_id, assets)
        held = await ctem_case_asset_retire.autonomy_waits(db, case, ctem_validation_targets.GATE)
    except Exception:  # the card is written whatever the scopes answer
        logger.info("CTEM validation scope card: scopes unreadable for case %s", case_id, exc_info=True)
        return ask
    return ctem_validation_scope_card.compose(ask, scopes, held=held)
