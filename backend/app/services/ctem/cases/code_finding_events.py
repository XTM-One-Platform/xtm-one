# SPDX-License-Identifier: Apache-2.0

"""Publishing code finding events after the commit."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)


def publish_after_commit(db: AsyncSession, pending: Any) -> None:
    """Raise the case events and live frames once the caller's commit lands."""
    from sqlalchemy import event

    from app.services.ctem.cases import case_publish

    def _after_commit(_session: Any) -> None:
        try:
            asyncio.get_running_loop().create_task(case_publish.publish_pending(pending))
        except RuntimeError:  # no loop: the scheduled sweep raises them
            logger.debug("CTEM sync finding events left to the sweep")

    event.listen(db.sync_session, "after_commit", _after_commit, once=True)
