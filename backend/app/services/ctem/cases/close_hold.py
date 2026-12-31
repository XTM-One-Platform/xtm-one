# SPDX-License-Identifier: Apache-2.0

"""What holds the close of a member its source closed."""

from __future__ import annotations

import logging

from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ctem_case import CtemCase
from app.services.ctem.assets import case_versions
from app.services.ctem.cases import open_gates
from app.services.ctem.core.check_results import VERSION_REMEDIATIONS

logger = logging.getLogger(__name__)


#: The lead of the note a source close leaves on a case whose remediation decision waits on a person (#4493).
CLOSE_PROPOSED = "close proposed: the source closed every member, the open remediation decision decides"


#: The lead of the note a source close leaves on a case whose running versions are still below the fix (#4493).
CLOSE_HELD_BELOW_FIXED = "close held: the running versions still read {count} asset(s) below the fixed version"


#: What holds the close of an accepted case whose gates or running versions could not be read (#6841).
CLOSE_HELD_UNREAD = "close held: the open decisions or the running versions could not be read"


async def source_close_hold(
    db: AsyncSession, case: CtemCase, *, strict: bool = False, decisions: bool = True
) -> str | None:
    """Why a source close must not resolve *case* (#4493), ``None`` when it may.

    * an open ``ctem.remediation.decision`` item of the case (``ctem:remediation:<id>``): the
      person's decision is not taken from them; the note proposes the close (:data:`CLOSE_PROPOSED`);
    * a patch or upgrade case whose running versions (``case_versions.for_case``) still read
      an asset below the fixed version: the code says the fix is not in (:data:`CLOSE_HELD_BELOW_FIXED`).

    A read that fails holds nothing: the close keeps its earlier behaviour. *strict* (an accepted risk, #6841): it
    holds the close. *decisions* false: the open decisions were asked by the very reopening the close undoes (#7453),
    so they hold nothing.
    """
    case_id = str(case.id)
    try:
        # A savepoint, so a failed read never aborts the close's transaction.
        async with db.begin_nested():
            keys = await open_gates.open_gate_item_keys(db, case_id) if decisions else set()
    except Exception:  # the gate read never breaks a close
        logger.info("CTEM source close: open gates of case %s not read", case_id, exc_info=True)
        if strict:
            return CLOSE_HELD_UNREAD
        keys = set()
    if f"ctem:remediation:{case_id}" in keys:
        return CLOSE_PROPOSED
    if (case.remediation_kind or "") not in VERSION_REMEDIATIONS:
        return None

    try:
        async with db.begin_nested():
            running = await case_versions.for_case(db, case)
    except Exception:  # the inventory never breaks a close
        logger.info("CTEM source close: running versions of case %s not read", case_id, exc_info=True)
        return CLOSE_HELD_UNREAD if strict else None
    below = (running or {}).get("assets_below_fixed") if isinstance(running, dict) else None
    if isinstance(below, int) and below > 0:
        return CLOSE_HELD_BELOW_FIXED.format(count=below)
    return None
