# SPDX-License-Identifier: Apache-2.0

"""The scheduled reads of the validation platforms: one schedule, one recording, no source named (#6849).

A source gives a :class:`SourceReading`: its provider, its trigger paths, how each kind of finding becomes a
signal (:class:`~app.services.ctem_code_findings.FindingSpec`) and the read itself. Everything else is here:
the 6-hour slot, the paths an administrator included, the integrations taken off a path, the credential of
each connected integration, and the recording through ``ctem_code_findings.record_findings``.

What a read says of a finding it no longer sees open is explicit, never deduced from its absence:

- a group with its finding: recorded, and reopened when the source had closed it;
- a group left empty: the source PROVED the finding gone, its case member closes;
- an :class:`Observation`: said on the case, nothing closes;
- a finding the read does not mention: nothing happens.

A read that failed or was cut records nothing, closes nothing and says nothing.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.ctem_code_findings import FindingSpec

logger = logging.getLogger(__name__)

#: The kind of every source read here, as the signal sources dialog lists it (``<provider>:sync``).
SOURCE_KIND = "sync"
CADENCE_SECONDS = 6 * 3600


@dataclass(frozen=True)
class Observation:
    """What a source says of a finding without proving it gone: a note on its case, once per new wording."""

    external_id: str
    reason: str
    evidence: Mapping[str, Any] = field(default_factory=dict)


@dataclass
class SourceRead:
    """What one read answers. ``findings``: per spec name, per group (one finding each), the finding or nothing."""

    findings: dict[str, dict[str, list[dict[str, Any]]]] = field(default_factory=dict)
    observations: list[Observation] = field(default_factory=list)
    #: Why the read is not whole. Any entry voids the read.
    errors: list[str] = field(default_factory=list)

    def add(self, spec: str, finding: dict[str, Any]) -> None:
        """Record *finding* (its ``external_id`` is ``<group>:<id>``) under *spec*."""
        self.findings.setdefault(spec, {})[finding["external_id"].split(":", 1)[0]] = [finding]

    def gone(self, spec: str, external_id: str) -> None:
        """The source proved the finding *external_id* gone."""
        self.findings.setdefault(spec, {}).setdefault(external_id.split(":", 1)[0], [])


#: ``(credential, paths included, integration id) -> read``.
Reader = Callable[[str, tuple[str, ...], str], Awaitable[SourceRead]]


@dataclass(frozen=True)
class SourceReading:
    """One source read on the schedule."""

    provider: str
    #: Per spec name, how its findings become signals.
    specs: Mapping[str, FindingSpec]
    read: Reader

    @property
    def paths(self) -> tuple[str, ...]:
        """Every trigger path the source feeds."""
        return tuple(dict.fromkeys(spec.trigger_path for spec in self.specs.values()))


def readings() -> tuple[SourceReading, ...]:
    """Every source read on this schedule."""
    from app.services import ctem_attackiq_findings, ctem_nodezero_findings, ctem_picus_findings

    return (ctem_nodezero_findings.READING, ctem_picus_findings.READING, ctem_attackiq_findings.READING)


async def _known_ids(db: AsyncSession, organization_id: uuid.UUID, provider: str) -> set[str]:
    """The findings of *provider* a case holds: the only ones a close or an observation can be about."""
    from app.models.ctem_signal import CtemSignal

    rows = await db.execute(
        select(CtemSignal.source_external_id).where(
            CtemSignal.organization_id == organization_id,
            CtemSignal.source_provider == provider,
            CtemSignal.case_id.is_not(None),
        )
    )
    return {key for key in rows.scalars().all() if key}


def recordable(
    groups: Mapping[str, list[dict[str, Any]]], known_groups: Iterable[str]
) -> dict[str, list[dict[str, Any]]]:
    """*groups* without the empty ones no case holds: they would close nothing (pure)."""
    known = set(known_groups)
    return {group: items for group, items in groups.items() if items or group in known}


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
        known_groups = {key.split(":", 1)[0] for key in known}
        for name, groups in read.findings.items():
            spec = reading.specs[name]
            kept = recordable(groups, known_groups)
            if spec.trigger_path not in paths or not kept:
                continue
            done = await ctem_code_findings.record_findings(
                db, kept, organization_id=organization_id, spec=spec, integration_id=integration_id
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

_RUNNING: set[asyncio.Task[Any]] = set()


def _task_name(provider: str) -> str:
    return f"ctem-{provider}-findings-sync"


async def _take_slot(provider: str, seconds: int) -> bool:
    try:
        from app.core.redis import redis_client

        client = await redis_client()
        return bool(await client.set(f"ctem:{provider}-findings-sync", "1", nx=True, ex=seconds))
    except Exception:  # no Redis: no slot, no run
        return False


async def paths_on(reading: SourceReading) -> tuple[str, ...]:
    """The paths of *reading* an administrator included (every one is off by default)."""
    from app.core.database import async_session
    from app.services.ctem_signal_sources import cached_exclusions, excluded_sources, is_excluded, remember_exclusions
    from app.services.organizations import get_primary

    cached = cached_exclusions()
    if cached is None:
        async with async_session() as db:
            primary = await get_primary(db)
            if primary is None:
                return ()
            excluded = await excluded_sources(db, primary.id)
        remember_exclusions(primary.id, excluded)
    else:
        excluded = cached[1]
    return tuple(p for p in reading.paths if not is_excluded(excluded, p, reading.provider, SOURCE_KIND))


async def _run(reading: SourceReading, paths: tuple[str, ...]) -> None:
    from app.core.database import async_session
    from app.services.organizations import get_primary

    try:
        async with async_session() as db:
            primary = await get_primary(db)
            if primary is None:
                return
            counts = await sync(db, primary.id, reading, paths)
        logger.info("CTEM %s findings sync: %s", reading.provider, counts)
    except Exception:
        logger.warning("CTEM %s findings sync failed", reading.provider, exc_info=True)


async def scheduled_pass(_deadline: float = 0.0) -> list[str]:
    """Start, detached, each source that is on, not running and whose slot is free; the providers started."""
    from app.core.config import settings

    if settings.is_copilot_like:
        return []
    started: list[str] = []
    for reading in readings():
        name = _task_name(reading.provider)
        if any(t.get_name() == name and not t.done() for t in _RUNNING):
            continue
        paths = await paths_on(reading)
        if not paths or not await _take_slot(reading.provider, CADENCE_SECONDS):
            continue
        task = asyncio.create_task(_run(reading, paths), name=name)
        _RUNNING.add(task)
        task.add_done_callback(_RUNNING.discard)
        started.append(reading.provider)
    return started
