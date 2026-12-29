# SPDX-License-Identifier: Apache-2.0

"""Retire once, after the upgrade, the cached case views that list an OpenAEV reference as an asset (#6699).

The asset names of a case are computed when its view is built: nothing stored has to change, only the views
built before.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select

from app.core.utils import format_exception_message

logger = logging.getLogger(__name__)

#: Set once the views were retired.
UPGRADE_MARKER_KEY = "ctem:object-reference-views:6699"


async def run_upgrade_repair() -> int:
    """Retire the views of every vertical once per installation; how many verticals. Never raises."""
    from app.core.database import async_session
    from app.core.redis import redis_client
    from app.models.ctem_case import CtemCase
    from app.services.ctem.cases.view_generation import forget_all_views

    try:
        client: Any = await redis_client()
        if await client.exists(UPGRADE_MARKER_KEY):
            return 0
        async with async_session() as db:
            verticals = {str(v or "cyber") for v in (await db.execute(select(CtemCase.vertical).distinct())).scalars()}
        for vertical in sorted(verticals):
            await forget_all_views(vertical)
        await client.set(UPGRADE_MARKER_KEY, datetime.now(UTC).isoformat())
        return len(verticals)
    except Exception as exc:
        logger.error("CTEM #6699 case views not retired at upgrade: %s", format_exception_message(exc))
        return 0
