# SPDX-License-Identifier: Apache-2.0

"""Preparing the reads the scope gate shares."""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

from app.services.ctem.signals import signal_inbox as ctem_signal_inbox

logger = logging.getLogger(__name__)


#: #4172: the build of the gate reads under way, kept across passes so a build longer than one pass completes.
_prepare_task: asyncio.Task[Any] | None = None


async def gate_reads_ready(deadline: float) -> bool:
    """#4349: :func:`_gate_reads_ready` for the decide passes (``new_signal_recheck``, ``lookup_retry``), ended by *deadline*.

    Called inside ``shared_reads(shared_gate_reads())``. A wait cut by *deadline* answers ``False``;
    the build it started keeps running in its own task and serves the next pass.
    """
    try:
        return await asyncio.wait_for(cached_reads_ready(deadline), timeout=max(0.0, deadline - time.monotonic()))
    except TimeoutError:
        return False


async def refresh_gate_reads() -> None:
    """#6628: build the kept gate reads again in the background, unless a build is under way.

    For a caller that knows the kept copy predates a profile save. The copy serves until the new one lands.
    """
    global _prepare_task
    organization_id = await ctem_signal_inbox._primary_organization_id()
    if organization_id is not None and (_prepare_task is None or _prepare_task.done()):
        _prepare_task = asyncio.ensure_future(_prepare(organization_id))


async def cached_reads_ready(deadline: float) -> bool:
    """#4172: whether the drain may record: the kept gate reads are fresh, built again ahead of expiry.

    The build (the organization's software profile, link index and OpenCRQ reads) runs in a task of
    its own, never under a delivery's :data:`RECORD_TIMEOUT_SECONDS`: a build cancelled with the
    delivery that started it was lost, and the next delivery started it again, so on a large
    inventory no delivery recorded. A refresh ahead of expiry runs in the background while the kept
    copy is still usable (under ``READ_CACHE_SECONDS``): the pass records on that copy and never waits.
    Without a usable copy, a build still running at the pass deadline keeps running; the pass records
    nothing (claims nothing) and the next pass takes the result. ``True`` without an organization.
    """
    from app.services.ctem.scoping import read_cache

    global _prepare_task
    organization_id = await ctem_signal_inbox._primary_organization_id()
    if organization_id is None:
        return True
    if _prepare_task is not None and _prepare_task.done():
        _prepare_task = None
    kept = ctem_signal_inbox._SHARED_GATE_READS.get(("profile", organization_id))
    age = time.monotonic() - kept[0] if kept is not None else None
    if age is not None and age < read_cache.READ_CACHE_SECONDS - ctem_signal_inbox.PREPARE_MARGIN_SECONDS:
        return True
    if _prepare_task is None:
        _prepare_task = asyncio.ensure_future(_prepare(organization_id))
    # The build this call waits on, held locally (#4671): a concurrent caller (a drain worker, the lookup
    # retry) clears the module's handle once it sees the build done, while this one is still waiting.
    task = _prepare_task
    if age is not None and age < read_cache.READ_CACHE_SECONDS:
        # A usable copy records while the refresh builds in the background: never wait on it.
        return True
    left = deadline - time.monotonic()
    if left > 0 and not task.done():
        await asyncio.wait({task}, timeout=left)
    if not task.done():
        # No usable copy and still building: this pass claims nothing, the next one takes the result.
        return False
    if _prepare_task is task:
        _prepare_task = None
    return True


async def _prepare(organization_id: Any) -> None:
    """Build the gate reads of *organization_id* into the kept cache, in a session of its own; never raises."""
    from app.core.database import intake_session
    from app.services.ctem.scoping import scope_gate_store as gate_store

    started = time.monotonic()
    try:
        async with intake_session() as db:
            unread = await gate_store.prepare_shared_reads(db, organization_id)
    except Exception:
        logger.error("CTEM signal inbox: gate reads not prepared", exc_info=True)
        return
    if unread:
        # #6248: never a silent partial build; the values not read are read again per signal.
        logger.error(
            "CTEM signal inbox: gate reads prepared in %.1fs without %s; each signal reads them again",
            time.monotonic() - started,
            ", ".join(unread),
        )
        return
    logger.info("CTEM signal inbox: gate reads prepared in %.1fs", time.monotonic() - started)
