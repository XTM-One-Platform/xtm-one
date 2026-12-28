# SPDX-License-Identifier: Apache-2.0

"""The cryptographic inventories read from Wiz, CrowdStrike and Cloudflare, stored once a day (#3976).

Slice 4a brought Wiz and CrowdStrike, slice 4b Cloudflare.

Tenable's components ride on the scanner sync (``ctem_scanner_findings``). The other
discovery sources state their cryptography outside any finding, so they are read here, with
the platform's connected integrations, read-only:

- ``wiz``: the Security Graph entities ``CERTIFICATE`` and ``ENCRYPTION_KEY``
  (``graphSearch``, paged), read by ``providers/wiz/crypto.py``;
- ``crowdstrike``: the Falcon Exposure Management external assets
  (``/fem/queries/external-assets/v1`` then ``/fem/entities/external-assets/v1``), read by ``providers/crowdstrike/crypto.py``;
- ``cloudflare``: every zone the API token reads, its settings and certificate packs
  (``/zones``, ``/zones/{id}/settings``, ``/zones/{id}/ssl/certificate_packs``), read by ``providers/cloudflare/crypto.py``;
- ``openaev``: the latest ``tls-pqc`` measure of each probed host (the injector's report on
  the inject's execution trace, #4073), read by ``providers/openaev/crypto.py``.

Each source is one daily pass (a Redis slot per provider, a backoff after a read that did not
complete), every connected integration of the provider read together and stored once through
``ctem_crypto_store.store_inventory``: complete when every integration was read, so the refs a
source no longer reports are cleared; a failed or cut read stores only what it read and erases
nothing. An integration taken off the ``<provider>:sync`` source in the signal sources drawer
is never read. Rules only, no model call; nothing is written to a source.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.integrations.providers.cloudflare.crypto import read_cloudflare
from app.integrations.providers.crowdstrike.crypto import read_crowdstrike
from app.integrations.providers.openaev.crypto import read_openaev
from app.integrations.providers.wiz.crypto import read_wiz
from app.services.ctem.sources import schedule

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


Reader = Callable[[str], Awaitable[CryptoRead]]

#: The crypto readers by provider key (Tenable's components ride on the scanner sync).
READERS: dict[str, Reader] = {
    "wiz": read_wiz,
    "crowdstrike": read_crowdstrike,
    "cloudflare": read_cloudflare,
    "openaev": read_openaev,
}


# ── the pass ────────────────────────────────────────────────────────────


async def sync_provider(db: AsyncSession, provider: str, organization_id: uuid.UUID) -> dict[str, int]:
    """Read every connected integration of *provider* and store its components once; the counts. Commits."""
    from app.services import ctem_crypto_store
    from app.services.ctem.sources import connected

    counts = {"read": 0, "failed": 0, "components": 0}
    components: list[Any] = []
    partial = False
    reader = READERS[provider]
    async for source in connected.walk(db, provider, organization_id):
        if not source.token:
            counts["failed"] += 1
            continue
        read = await reader(source.token)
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
    return [provider for provider in READERS if await schedule.start(schedule_of(provider))]
