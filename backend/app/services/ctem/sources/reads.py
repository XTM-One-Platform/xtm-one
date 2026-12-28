# SPDX-License-Identifier: Apache-2.0

"""The scheduled reads the providers declare: one schedule, one recording, no source named (#6849, #7208).

The module a provider declares (``register_signal_sources(scheduled_read=...)``) exposes one of two things. A
``SCHEDULE`` is a ``schedule.ScheduledRead`` that reads and records by itself; the pass of its source starts it by
provider (:func:`start`). A ``READING`` is a ``SourceReading`` (``contract``): its provider, its trigger paths, how
each kind of finding becomes a signal (:class:`~app.services.ctem_code_findings.FindingSpec`) and the read itself.
Everything else about it is here: the 6-hour cadence, the integrations taken off a path, the credential of each
connected integration, and the recording through ``ctem_code_findings.record_findings``.

What a read says of a finding it no longer sees open is explicit, never deduced from its absence:

- a group with its finding: recorded, and reopened when the source had closed it;
- a group left empty: the source PROVED the finding gone, it is fixed and its case member closes;
- an ``Observation``: said on the case, nothing closes;
- a finding the read does not mention: nothing happens.

A read that failed or was cut records nothing, closes nothing and says nothing.

Two other declarations are run from here (#7208): ``pass_read``, a read made inside a background pass
(:func:`read_in_pass`), and ``after_asset_writes``, run after a write of inventory assets.
"""

from __future__ import annotations

import importlib
import logging
import uuid
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.ctem.sources import schedule
from app.services.ctem.sources.contract import SOURCE_KIND, SourceRead, SourceReading

logger = logging.getLogger(__name__)

CADENCE_SECONDS = 6 * 3600


def readings() -> tuple[SourceReading, ...]:
    """Every source read and recorded here: the ``READING`` of each declared module that has one."""
    from app.services.ctem_signal_sources import SCHEDULED_READERS

    modules = (importlib.import_module(module) for module in SCHEDULED_READERS.values())
    return tuple(module.READING for module in modules if hasattr(module, "READING"))


async def _known_ids(db: AsyncSession, organization_id: uuid.UUID, provider: str) -> set[str]:
    """The findings of *provider* a case holds: the only ones an observation can be about."""
    from app.models.ctem_signal import CtemSignal

    rows = await db.execute(
        select(CtemSignal.source_external_id).where(
            CtemSignal.organization_id == organization_id,
            CtemSignal.source_provider == provider,
            CtemSignal.case_id.is_not(None),
        )
    )
    return {key for key in rows.scalars().all() if key}


async def sync(
    db: AsyncSession, organization_id: uuid.UUID, reading: SourceReading, paths: tuple[str, ...]
) -> dict[str, int]:
    """Read every connected integration of the source and record what it answers. Commits per kind of finding."""
    from app.models.integration import Integration
    from app.services import ctem_case_loop, ctem_code_findings
    from app.services.ctem_signal_sources import excluded_integrations, integration_excluded, platform_connected_ids
    from app.services.integration_tools import _get_token

    counts = {"recorded": 0, "closed": 0, "observed": 0, "failed": 0}
    if not paths:
        return counts
    connected = await platform_connected_ids(db, (reading.provider,))
    taken_off = await excluded_integrations(db, organization_id)
    for integration_id in sorted(connected.get(reading.provider) or set()):
        if integration_excluded(taken_off, reading.provider, SOURCE_KIND, "", integration_id):
            continue
        integration = await db.get(Integration, uuid.UUID(integration_id))
        if integration is None:
            continue
        owner = str(integration.user_id) if integration.user_id else None
        token = await _get_token(db, integration_id, reading.provider, user_id=owner, integ=integration)
        read = await _read(reading, str(token or "").strip(), paths, integration_id)
        if read.errors:
            logger.info("CTEM %s read not whole on %s: %s", reading.provider, integration_id, read.errors[:3])
            counts["failed"] += 1
            continue
        known = await _known_ids(db, organization_id, reading.provider)
        for name, groups in read.findings.items():
            spec = reading.specs[name]
            if spec.trigger_path not in paths or not groups:
                continue
            done = await ctem_code_findings.record_findings(
                db, groups, organization_id=organization_id, spec=spec, integration_id=integration_id
            )
            await db.commit()
            counts["recorded"] += done["recorded"]
            counts["closed"] += done["closed"]
        for seen in read.observations:
            if seen.external_id in known:
                counts["observed"] += await ctem_case_loop.record_source_contradiction(
                    db,
                    organization_id=organization_id,
                    provider=reading.provider,
                    external_id=seen.external_id,
                    reason=seen.reason,
                    evidence=seen.evidence,
                    kind="note",
                )
        await db.commit()
    return counts


async def _read(reading: SourceReading, token: str, paths: tuple[str, ...], integration_id: str) -> SourceRead:
    """The read of one integration; a missing credential or a crash is an error of the read, never raised."""
    if not token:
        return SourceRead(errors=["no credential"])
    try:
        return await reading.read(token, paths, integration_id)
    except Exception as exc:  # reported, never guessed
        logger.warning("CTEM %s read failed", reading.provider, exc_info=True)
        return SourceRead(errors=[type(exc).__name__])


# ── the schedule ────────────────────────────────────────────────────────


def schedule_of(reading: SourceReading) -> schedule.ScheduledRead:
    """The 6-hourly read of *reading*, of the paths an administrator included alone."""
    return schedule.ScheduledRead(
        label=f"{reading.provider} findings",
        provider=reading.provider,
        paths=reading.paths,
        slot=f"ctem:{reading.provider}-findings-sync",
        task=f"ctem-{reading.provider}-findings-sync",
        cadence=CADENCE_SECONDS,
        run=lambda db, organization_id, paths: sync(db, organization_id, reading, paths),
    )


def declared(provider: str) -> schedule.ScheduledRead:
    """The scheduled read *provider* declared: its own ``SCHEDULE``, else the 6-hourly read of its ``READING``."""
    from app.services.ctem_signal_sources import SCHEDULED_READERS

    module = importlib.import_module(SCHEDULED_READERS[provider])
    return module.SCHEDULE if hasattr(module, "SCHEDULE") else schedule_of(module.READING)


async def start(provider: str) -> bool:
    """Start the read *provider* declared, detached, when it is due (``schedule.start``); whether it started."""
    return await schedule.start(declared(provider))


async def read_in_pass(provider: str, db: AsyncSession, deadline: float) -> dict[str, Any] | None:
    """Run the read *provider* declared for a pass, to its *deadline*; ``None`` when off, not due or not connected."""
    from app.services.ctem_signal_sources import PASS_READERS

    module = importlib.import_module(PASS_READERS[provider])
    counts: dict[str, Any] | None = await module.scheduled_pass(db, deadline=deadline)
    return counts


async def after_asset_writes(db: AsyncSession, organization_id: uuid.UUID) -> None:
    """Run what the providers declared for after a write of inventory assets. The caller commits."""
    from app.services.ctem_signal_sources import ASSET_WRITE_READERS

    for module in ASSET_WRITE_READERS.values():
        await importlib.import_module(module).evaluate(db, organization_id)


async def scheduled_pass(_deadline: float = 0.0) -> list[str]:
    """Start, detached, each ``READING`` that is on, not running and whose slot is free; the providers started."""
    return [reading.provider for reading in readings() if await schedule.start(schedule_of(reading))]
