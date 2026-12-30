# SPDX-License-Identifier: Apache-2.0

"""The cryptographic inventories the providers read outside their findings, stored once a day (#3976, #7208).

A discovery source that states its cryptography apart from any finding declares the module reading it
(``register_signal_sources(crypto_read=...)``): its ``read_crypto(token)`` answers a :class:`CryptoRead` and
never raises; a module that picks who reads exposes ``read_integration(integration_id)`` too, used instead.
It is read here with the platform's connected integrations, read-only. The components a
scanner's export states ride on the scanner sync instead (``ctem_scanner_findings``).

Each source is one daily pass (a Redis slot per provider, a backoff after a read that did not
complete), every connected integration of the provider read together and stored once through
``crypto_store.store_inventory``: complete when every integration was read, so the refs a
source no longer reports are cleared; a failed or cut read stores only what it read and erases
nothing. An integration taken off the ``<provider>:sync`` source in the signal sources drawer
is never read. Rules only, no model call; nothing is written to a source.
"""

from __future__ import annotations

import importlib
import logging
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Literal, Self

import httpx
from sqlalchemy.ext.asyncio import AsyncSession

from app.services import exposure_findings
from app.services.ctem.signals.signal_sources import CRYPTO_READERS
from app.services.ctem.surface import connected as ctem_connected
from app.services.ctem.surface import crypto_store as ctem_crypto_store

logger = logging.getLogger(__name__)

#: The kind of the source on the drawer, shared with the scanner sync: ``<provider>:sync``.
SOURCE_KIND = "sync"
#: The path the drawer exclusion is read on (the scanner sync's).
TRIGGER_PATH = "new_vulnerability"
CADENCE_HOURS = 24
BACKOFF_SECONDS = 3600
#: Graph entities and external assets read per integration at most (past it the read is cut).
MAX_ENTITIES = 20000
#: Where the last read of an integration is kept on its intake row (``exposure_findings.record_run``).
RUN_KEY = "crypto_read"


#: Why a read was not made, when its source's page says it in its own words (:class:`CryptoRead`).
Reason = Literal["", "no_account", "outdated", "unexpected"]


@dataclass
class CryptoRead:
    """What one source read answers: its components, or the error that stopped it (nothing stored then)."""

    components: list[Any] = field(default_factory=list)
    error: str = ""
    #: The read was cut by a cap: its components are stored, but as a partial read that erases nothing.
    partial: bool = False
    #: ``no_account``: not one identity the platform can read as has an account on the source. ``outdated``: the
    #: source must be updated first. ``unexpected``: an exception. Empty: ``error`` is all there is to say.
    reason: Reason = ""

    @classmethod
    def unexpected(cls) -> Self:
        """The read an exception stopped: its class name is for the log, never for the page of the source."""
        return cls(error="unexpected error", reason="unexpected")


# ── the pass ────────────────────────────────────────────────────────────


async def _read_source(reader: Any, source: ctem_connected.Connected) -> CryptoRead:
    """The read of one integration: by its id when the reader picks who reads, else with its owner's credential."""
    read: CryptoRead
    if hasattr(reader, "read_integration"):
        read = await reader.read_integration(source.integration_id)
    elif source.token:
        read = await reader.read_crypto(source.token)
    else:
        read = CryptoRead(error="no credential")
    if _names_an_exception(read.error):
        logger.info("CTEM crypto read stopped on %s: %s", source.integration_id, read.error)
        return CryptoRead.unexpected()
    return read


def _names_an_exception(error: str) -> bool:
    """Whether *error* ends with an exception's class name: what ``format_network_error`` writes for one with no text."""
    named = getattr(httpx, error.rpartition(": ")[2], None)
    return isinstance(named, type) and issubclass(named, Exception)


async def sync_provider(db: AsyncSession, provider: str, organization_id: uuid.UUID) -> dict[str, int]:
    """Read every connected integration of *provider* and store its components once; the counts. Commits.

    What each read did is kept on its integration (:data:`RUN_KEY`), so its source says why one was not made.
    ``no_account`` counts the integrations nobody has an account on: a retry within the hour would be refused
    the same way, so they wait for the next daily read and are no failure of the pass (#7332).
    """
    counts = {"read": 0, "failed": 0, "no_account": 0, "components": 0}
    components: list[Any] = []
    partial = False
    reader = importlib.import_module(CRYPTO_READERS[provider])
    async for source in ctem_connected.walk(db, provider, organization_id):
        started = datetime.now(UTC).isoformat()
        read = await _read_source(reader, source)
        run = exposure_findings.run_status(started, read=len(read.components), error=read.error)
        await exposure_findings.record_run(
            db, source.integration_id, provider, {**run, "reason": read.reason}, key=RUN_KEY
        )
        if read.error:
            logger.info("CTEM %s crypto read unread on %s: %s", provider, source.integration_id, read.error)
            counts["no_account" if read.reason == "no_account" else "failed"] += 1
            continue
        counts["read"] += 1
        partial = partial or read.partial
        components.extend(read.components)
    counts["components"] = len(components)
    unread = counts["failed"] + counts["no_account"]
    if not counts["read"] and unread:
        return counts
    try:
        stored = await ctem_crypto_store.store_inventory(
            db, organization_id, provider, components, complete=not unread and not partial
        )
        await db.commit()
        logger.info("CTEM %s crypto inventory: %s", provider, stored)
    except Exception:
        await db.rollback()
        logger.warning("CTEM %s crypto inventory not stored", provider, exc_info=True)
        counts["failed"] += 1
    return counts
