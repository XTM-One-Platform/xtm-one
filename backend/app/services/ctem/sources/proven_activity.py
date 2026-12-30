# SPDX-License-Identifier: Apache-2.0

"""The sensor activity a scanner read may settle its findings on (#7319).

A read dates each device by what its source says of it, and an active status is dated by the check-in. For a device the
inventory knows silent, or one whose findings are held, that date proves nothing: the source is asked for the data the
sensor sent, by the one rule of ``services/sensor_activity``. Every other device keeps the date of the read.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Mapping
from dataclasses import replace
from datetime import UTC, datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.services import sensor_activity
from app.services.ctem.assets import live_devices
from app.services.exposure_finding_holds import DeviceActivity

logger = logging.getLogger(__name__)


async def _doubtful(db: AsyncSession, organization_id: uuid.UUID, provider: str, integration_id: str) -> set[str]:
    """The devices of *provider* stored silent, and those of the integration with a held finding (lower case)."""
    from app.models.exposure_finding import ExposureFinding as F
    from app.models.organization_asset_record import OrganizationAssetRecord as Rec
    from app.services.exposure_findings import provider_keys

    silent = await db.execute(
        select(Rec.external_id).where(
            Rec.organization_id == organization_id,
            func.lower(Rec.source) == provider,
            Rec.fields["sensor_status"].astext == sensor_activity.SILENT,
        )
    )
    held = await db.execute(
        select(F.asset_key)
        .where(
            F.organization_id == organization_id,
            F.source_provider.in_(provider_keys([provider])),
            F.integration_id == str(integration_id).lower()[:64],
            F.held_at.is_not(None),
        )
        .distinct()
    )
    return {str(value).lower() for value in (*silent.scalars(), *held.scalars())}


def proven(
    stated: DeviceActivity,
    event: datetime | None,
    read: sensor_activity.ActivityRead,
    *,
    stale_days: int,
    now: datetime,
) -> DeviceActivity:
    """*stated* with the activity its source proves (pure): *event*, else none.

    An activity the source refuses to give leaves the check-in of an active status as a claim, which settles the held
    findings once it lasted the staleness threshold (``exposure_finding_holds.settle``).
    """
    if event is not None or not read.error:
        quiet = event or now - timedelta(days=read.lookback_days)
        return replace(stated, active_at=event, quiet_since=quiet, sensor_silent=True)
    claimed = stated.contact_at if read.refused and stated.active_at is not None else None
    return replace(
        stated, active_at=None, sensor_silent=True, claimed_at=claimed, claim_lasts=timedelta(days=stale_days)
    )


async def of_read(
    db: AsyncSession,
    organization_id: uuid.UUID,
    provider: str,
    integration_id: str,
    bearer: str,
    activity: Mapping[str, DeviceActivity] | None,
) -> Mapping[str, DeviceActivity] | None:
    """*activity* with the doubtful devices dated by the data their sensor sent. Ends the transaction before it asks."""
    reading = sensor_activity.reading_of(provider)
    if reading is None or not activity:
        return activity
    doubtful = await _doubtful(db, organization_id, provider, integration_id)
    names = {device.lower(): device for device in activity}
    ids = sorted(doubtful & names.keys())
    if not ids:
        return activity
    stale_days = await live_devices.stale_after_days(db, organization_id)
    await db.commit()
    now = datetime.now(UTC)
    out = dict(activity)
    async for batch, read in sensor_activity.ask_all(reading, [bearer], ids):
        if read.error:
            logger.warning(
                "CTEM %s sync: sensor activity of %s device(s) not read: %s", provider, len(batch), read.error
            )
        for device in batch:
            name = names[device]
            out[name] = proven(activity[name], read.events.get(device), read, stale_days=stale_days, now=now)
    return out
