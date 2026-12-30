# SPDX-License-Identifier: Apache-2.0

"""The software OpenCTI says a threat targets or uses (#2523).

The OpenCTI listener records a threat (an intrusion set, a threat actor, a
campaign, a malware) from the event payload alone: its evidence never holds
the threat's ``targets`` / ``uses`` relationships, so the scope gate
(``scope_gate.resolve``) has no software to match and the signal falls
to ``subject_unresolved``. This module reads, with the recorder's own OpenCTI
access (the segregation rule of #933, as :mod:`ctem_cve_software`), the
Software the threat reaches through ``targets`` and ``uses`` (the threat as
source), and the Software that ``has`` each Vulnerability it targets, and
answers their names and CPEs; the gate matches them like any software the
evidence names.

Never raises: a read that cannot answer says why in the second value, and
the gate records it (``reconcile.threat_lookup``) instead of guessing.
"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid

import httpx
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.utils import format_exception_message
from app.integrations.providers.opencti import threat_reads
from app.services.ctem.assets import cve_software
from app.services.ctem.assets.cve_software import (
    _READ_DEADLINE,
    LOOKUP_FAILED,
    LOOKUP_NO_ACCESS,
    LOOKUP_NO_READER,
    LOOKUP_READ,
)

logger = logging.getLogger(__name__)

#: Seconds the whole OpenCTI read of one threat may take; past it the gate decides without it.
LOOKUP_TIMEOUT_SECONDS = 15.0


def read_timeout() -> float | None:
    """#4293: this module's :data:`LOOKUP_TIMEOUT_SECONDS` cut to the pass read deadline, ``None`` past it."""
    deadline = _READ_DEADLINE.get()
    if deadline is None:
        return LOOKUP_TIMEOUT_SECONDS
    left = deadline - time.monotonic()
    return min(LOOKUP_TIMEOUT_SECONDS, left) if left > 0 else None


async def threat_software(
    db: AsyncSession, reader: uuid.UUID | None, threat_id: str, *, release: bool = False
) -> tuple[tuple[str, ...], str]:
    """``(software, how the read went)`` for *threat_id*, read with *reader*'s own OpenCTI access.

    *release* True hands the pooled connection back before the OpenCTI call: only a
    caller with no savepoint open (the bulk prefetch, ``prepare_cve_reads``) passes it (#2516).
    """
    if reader is None:
        return (), await cve_software.unread_reason(db, LOOKUP_NO_READER)
    timeout = read_timeout()
    if timeout is None:
        logger.info("CTEM scope gate: OpenCTI threat lookup not read, the pass deadline has passed")
        return (), LOOKUP_FAILED
    from app.integrations.providers.opencti.capabilities import attach_probe

    try:
        cred = await cve_software.opencti_access(db, reader, release=release)
    except Exception as exc:  # unreadable credentials: nothing is guessed
        logger.info("CTEM scope gate: OpenCTI access unreadable: %s", format_exception_message(exc))
        return (), LOOKUP_NO_ACCESS
    if cred is None:
        return (), await cve_software.unread_reason(db, LOOKUP_NO_ACCESS)
    base_url, headers = cred
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            found = await asyncio.wait_for(
                threat_reads.read_threat_software(client, base_url, attach_probe(headers, base_url), threat_id),
                timeout=timeout,
            )
    except TimeoutError:
        logger.warning("CTEM scope gate: OpenCTI threat lookup timed out after %.1fs", timeout)
        found = None
    except Exception as exc:
        logger.warning("CTEM scope gate: OpenCTI threat lookup failed: %s", format_exception_message(exc))
        found = None
    if found is None:
        return (), LOOKUP_FAILED
    return tuple(found), LOOKUP_READ
