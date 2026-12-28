# SPDX-License-Identifier: Apache-2.0

"""The cryptographic inventories the providers read outside their findings, stored once a day (#3976, #7208).

A discovery source that states its cryptography apart from any finding declares the module reading it
(``register_signal_sources(crypto_read=...)``): its ``read_crypto(token)`` answers a :class:`CryptoRead` and
never raises. It is read here with the platform's connected integrations, read-only. The components a
scanner's export states ride on the scanner sync instead (``ctem_scanner_findings``).

Each source is one daily pass (a Redis slot per provider, a backoff after a read that did not
complete), every connected integration of the provider read together and stored once through
``ctem_crypto_store.store_inventory``: complete when every integration was read, so the refs a
source no longer reports are cleared; a failed or cut read stores only what it read and erases
nothing. An integration taken off the ``<provider>:sync`` source in the signal sources drawer
is never read. Rules only, no model call; nothing is written to a source.
"""

from __future__ import annotations

import importlib
import logging
import uuid
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.services.ctem.sources import schedule
from app.services.ctem_signal_sources import CRYPTO_READERS

logger = logging.getLogger(__name__)

#: The kind of the source on the drawer, shared with the scanner sync: ``<provider>:sync``.
SOURCE_KIND = "sync"
#: The path the drawer exclusion is read on (the scanner sync's).
TRIGGER_PATH = "new_vulnerability"
CADENCE_HOURS = 24
BACKOFF_SECONDS = 3600
#: Graph entities and external assets read per integration at most (past it the read is cut).
MAX_ENTITIES = 20000


@dataclass
class CryptoRead:
    """What one source read answers: its components, or the error that stopped it (nothing stored then)."""

    components: list[Any] = field(default_factory=list)
    error: str = ""
    #: The read was cut by a cap: its components are stored, but as a partial read that erases nothing.
    partial: bool = False


# ── the pass ────────────────────────────────────────────────────────────


async def sync_provider(db: AsyncSession, provider: str, organization_id: uuid.UUID) -> dict[str, int]:
    """Read every connected integration of *provider* and store its components once; the counts. Commits."""
    from app.services import ctem_crypto_store
    from app.services.ctem.sources import connected

    counts = {"read": 0, "failed": 0, "components": 0}
    components: list[Any] = []
    partial = False
    reader = importlib.import_module(CRYPTO_READERS[provider])
    async for source in connected.walk(db, provider, organization_id):
        if not source.token:
            counts["failed"] += 1
            continue
        read: CryptoRead = await reader.read_crypto(source.token)
        if read.error:
            logger.info("CTEM %s crypto read unread on %s: %s", provider, source.integration_id, read.error)
            counts["failed"] += 1
            continue
        counts["read"] += 1
        partial = partial or read.partial
        components.extend(read.components)
    counts["components"] = len(components)
    if not counts["read"] and counts["failed"]:
        return counts
    try:
        stored = await ctem_crypto_store.store_inventory(
            db, organization_id, provider, components, complete=counts["failed"] == 0 and not partial
        )
        await db.commit()
        logger.info("CTEM %s crypto inventory: %s", provider, stored)
    except Exception:
        await db.rollback()
        logger.warning("CTEM %s crypto inventory not stored", provider, exc_info=True)
        counts["failed"] += 1
    return counts


def schedule_of(provider: str) -> schedule.ScheduledRead:
    """The daily crypto read of *provider*, on while its ``<provider>:sync`` source is (the scanner sync's rule)."""
    return schedule.ScheduledRead(
        label=f"{provider} crypto",
        provider=provider,
        paths=(TRIGGER_PATH,),
        slot=f"ctem:crypto-sync:{provider}",
        task=f"ctem-crypto-sync:{provider}",
        cadence=CADENCE_HOURS * 3600,
        backoff=BACKOFF_SECONDS,
        run=lambda db, organization_id, _paths: sync_provider(db, provider, organization_id),
    )


async def scheduled_pass(_deadline: float = 0.0) -> list[str]:
    """Start, detached, the crypto read of each provider whose daily slot is free; the providers started."""
    return [provider for provider in CRYPTO_READERS if await schedule.start(schedule_of(provider))]
