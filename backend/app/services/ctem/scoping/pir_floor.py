# SPDX-License-Identifier: Apache-2.0

"""The lowest PIR score a signal needs."""

from __future__ import annotations

import logging
from typing import Any

from app.services.ctem.scoping import active_pirs, trigger_rules

logger = logging.getLogger(__name__)


async def pir_floor(db: Any, organization_id: Any, pirs: object, *, kind: str = "threat") -> bool:
    """#1678: whether a PIR score at delivery reaches the policy's threshold for *kind* (threat, vulnerability).

    The relevance floor of the seeded threat signal run: below it the signal
    is kept for the weekly sweep and starts no run. A profile that cannot be
    read holds the policy defaults.
    """
    from app.services.organization import profile as org_context

    if not pirs:
        return False
    try:
        _row, profile = await org_context.current_profile(db, organization_id)
    except Exception:
        logger.warning("CTEM relevance floor: the organization profile was not read", exc_info=True)
        profile = None
    active = await active_pirs.active_of(db, profile)
    if active is not None and isinstance(pirs, list):
        # #7328: a PIR disabled in the Intelligence policy, or gone from OpenCTI, flags nothing.
        pirs = [p for p in pirs if isinstance(p, dict) and active_pirs.pir_key(p.get("pir_id")) in active]
    policy = getattr(profile, "prioritization_policy", None)
    # Each PIR's own minimum from the Intelligence policy (#2435), the policy's minimum for *kind* otherwise.
    return trigger_rules.pir_floor_met(
        pirs, trigger_rules.threshold_for(policy, kind), getattr(profile, "pir_min_scores", None) or {}
    )
