# SPDX-License-Identifier: Apache-2.0

"""When the crypto inventory of a source is read."""

from __future__ import annotations

from app.services.ctem.signals.signal_sources import CRYPTO_READERS
from app.services.ctem.sources import schedule
from app.services.ctem.surface import crypto_sync as ctem_crypto_sync


def schedule_of(provider: str) -> schedule.ScheduledRead:
    """The daily crypto read of *provider*, on while its ``<provider>:sync`` source is (the scanner sync's rule)."""
    return schedule.ScheduledRead(
        label=f"{provider} crypto",
        provider=provider,
        paths=(ctem_crypto_sync.TRIGGER_PATH,),
        slot=f"ctem:crypto-sync:{provider}",
        task=f"ctem-crypto-sync:{provider}",
        cadence=ctem_crypto_sync.CADENCE_HOURS * 3600,
        backoff=ctem_crypto_sync.BACKOFF_SECONDS,
        run=lambda db, organization_id, _paths: ctem_crypto_sync.sync_provider(db, provider, organization_id),
    )


async def scheduled_pass(_deadline: float = 0.0) -> list[str]:
    """Start, detached, the crypto read of each provider whose daily slot is free; the providers started."""
    return [provider for provider in CRYPTO_READERS if await schedule.start(schedule_of(provider))]
