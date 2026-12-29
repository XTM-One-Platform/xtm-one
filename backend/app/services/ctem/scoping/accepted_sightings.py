# SPDX-License-Identifier: Apache-2.0

"""A new sighting on an accepted risk."""

from __future__ import annotations

import logging
from collections.abc import Iterable
from datetime import datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.services.ctem.risks import accepted_device as ctem_accepted_device

if TYPE_CHECKING:
    from app.services.ctem.risks.accepted_risks import Entry

logger = logging.getLogger(__name__)


def signal_sides(signal: Any, fix: Any) -> tuple[set[str], set[str]]:
    """``({CVE, ...}, {fix key, ...})`` a device signal names, CVEs upper case (pure)."""
    from app.services.ctem.risks import case_keys
    from app.services.ctem.scoping import fix_resolution

    cves = set(case_keys.signal_cves(signal))
    keys = [
        str(getattr(fix, "key", "") or ""),
        *(getattr(fix, "extra_keys", ()) or ()),
        *(getattr(fix, "aliases", ()) or ()),
    ]
    cves |= {c for c in (case_keys.cve_of_key(k) for k in keys) if c}
    named = fix_resolution.device_fix_of(signal)
    fixes = {k for k in keys if k.startswith(fix_resolution.FIX_KEY_PREFIX)}
    if named is not None:
        fixes.add(named.key)
    return cves, fixes


async def hold_on_accepted(db: AsyncSession, signal: Any, fix: Any, *, vertical: str, now: datetime) -> Any:
    """Keep *signal* off every case while the ledger covers what it names; the entry that ends first, else ``None``.

    When its devices could not be compared, or an acceptance is not in the ledger yet, something is answered and the
    signal left as it is, so the next sweep decides it (#6703). The caller holds the key lock and commits.
    """
    from app.services.ctem.risks import accepted_risks as ledger
    from app.services.ctem.scoping import acceptance_cover

    reading = await acceptance_cover.covering(db, signal, vertical=vertical, now=now)
    if not reading.held:
        # #6841: the flaw of an accepted risk that ended as fixed came back before its end date.
        from app.services.ctem.scoping.acceptance_restore import restore_for

        reading = await restore_for(db, signal, vertical=vertical, now=now) or reading
    if not reading.held:
        if await ledger.fill_owed(db, signal.organization_id, vertical):
            logger.info("CTEM #6744: signal %s waits, an accepted risk is not in the ledger yet", signal.id)
            return reading
        return None
    if reading.unread:
        logger.info("CTEM #6703: signal %s waits, its devices not compared", signal.id)
        return reading.held[0]
    await ctem_accepted_device.write_accepted(db, signal, reading, now)
    note_sighting(db, signal, reading.held, now)
    return ctem_accepted_device.first_to_end(reading.held)


def note_sighting(db: AsyncSession, signal: Any, entries: Iterable[Entry], now: datetime) -> None:
    """Record the held *signal* on each case *entries* come from; an entry with no case has none to tell."""
    from types import SimpleNamespace

    from app.services.ctem.scoping.sighting_events import sighting_event

    for case_id in dict.fromkeys(entry.case_id for entry in entries if entry.case_id is not None):
        db.add(sighting_event(SimpleNamespace(id=case_id), signal, ctem_accepted_device.SIGHTING_NOTE, now, accepted=True))
