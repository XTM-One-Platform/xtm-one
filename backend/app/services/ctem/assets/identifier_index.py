# SPDX-License-Identifier: Apache-2.0

"""The identifier index of the inventory, held by this worker (#4152, #6303)."""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from typing import Any

from app.core.utils import format_exception_message
from app.services.ctem.core import own_session

logger = logging.getLogger(__name__)


#: How long an organization's primary asset index answers the next view builds of this worker (#4152).
REACH_MEMO_SECONDS = 60.0


#: Seconds past :data:`REACH_MEMO_SECONDS` the held index still answers while it is read again in
#: the background (#4152). On ctem.one (build 31af6da, 1,941 members) the index read was the slowest
#: step of a warm view build, 2.4 to 3.1 s; on build 4a19539 the views of the 15-minute CTEM
#: supervision still read it cold (1.0 to 2.9 s), past a 300 s window. A link, record or installed
#: software change reaches the case view within 900 s, as the OpenCTI reads served stale do.
REACH_STALE_SECONDS = 840.0


REACH_MEMO_MAX = 64


#: #6303: each organization's identifier index as this worker last read it, with the time of its read. A
#: case view that found no cached view scanned and normalised every source record of the organization to
#: fold the few names of one case: most of the 2.1 to 3.6 s of its ``source`` phase on ctem.one. Held
#: with the windows of the primary asset index (:data:`REACH_MEMO_SECONDS`, :data:`REACH_STALE_SECONDS`):
#: a renamed or merged asset reaches the fold of a case view within 900 s, and at the read that follows
#: the first one past 60 s.
_identifier_memo: dict[str, tuple[float, Any]] = {}


#: The one read of each organization's index in flight on this worker, shared by its callers.
_IDENTIFIER_READS: dict[str, asyncio.Task[Any]] = {}


async def identifier_index_apart(organization_id: uuid.UUID) -> Any:
    """The inventory's identifier index in a database session of its own, read beside the product reads
    of a view build (#4152). ``None`` when it cannot be read: the fold then reads it itself, or not."""
    from app.services.inventory import asset_store

    started = time.monotonic()
    try:
        async with own_session.open_session() as own:
            index = await asset_store.identifier_index(own, organization_id)
    except Exception as exc:  # the fold never fails a view build
        logger.info("CTEM cases: inventory identifier index unread: %s", format_exception_message(exc))
        return None
    if len(_identifier_memo) >= REACH_MEMO_MAX:
        _identifier_memo.clear()
    _identifier_memo[str(organization_id)] = (started, index)
    return index


def read_identifier_index(organization_id: uuid.UUID) -> asyncio.Task[Any]:
    key = str(organization_id)
    running = _IDENTIFIER_READS.get(key)
    if running is None:
        running = asyncio.create_task(identifier_index_apart(organization_id), name="ctem-identifier-index-read")
        _IDENTIFIER_READS[key] = running
        running.add_done_callback(lambda _t: _IDENTIFIER_READS.pop(key, None))
    return running


async def held_identifier_index(organization_id: uuid.UUID) -> Any:
    """The identifier index this worker holds for *organization_id*, read again in the background once it is
    :data:`REACH_MEMO_SECONDS` old (#6303). A cold one is read once for every concurrent caller; ``None``
    when it cannot be read. A cancelled caller leaves the shared read running for the others."""
    held = _identifier_memo.get(str(organization_id))
    if held is not None:
        age = time.monotonic() - held[0]
        if age < REACH_MEMO_SECONDS + REACH_STALE_SECONDS:
            if age >= REACH_MEMO_SECONDS:
                read_identifier_index(organization_id)
            return held[1]
    return await asyncio.shield(read_identifier_index(organization_id))
