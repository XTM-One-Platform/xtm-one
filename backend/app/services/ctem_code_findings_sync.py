# SPDX-License-Identifier: Apache-2.0

"""The findings readers of the code sources (GitHub, GitLab), apart from every inventory sync (#5219).

The repository asset sync (``organization_context_code.read_repositories``) reads repositories and their
dependencies only. The open findings of a code source are read here, on their own daily schedule, with each
connected integration's own credential, whether or not a repository sync is configured:

- GitHub: the open Dependabot and code scanning alerts of every repository the integration reaches, keyed by
  the repository's full name (the asset key its webhook deliveries write, so a read alert and a delivered one
  are the same finding);
- GitLab: the vulnerabilities of each project's dependency list (GitLab Ultimate), keyed by the project id.

Each integration's run (started, read, written, skipped, error) is kept on its intake row
(``exposure_findings.record_run``), so the Sources row says what the reader did. A repository whose findings
were not read whole keeps its stored findings (never closed); a refused listing is the run's error.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import Awaitable, Callable
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

#: The code providers read here.
PROVIDERS: tuple[str, ...] = ("github", "gitlab")
SOURCE_KIND = "sync"
CADENCE_HOURS = 24
BACKOFF_SECONDS = 3600
_SLOT_KEY = "ctem:code-findings:{provider}"
_RUNNING: set[asyncio.Task[Any]] = set()

#: ``(source, token, api) -> CodeFindingsRead``; a test replaces it.
Reader = Callable[[str, str, str], Awaitable[Any]]


def _default_reader(source: str, token: str, api: str) -> Awaitable[Any]:
    from app.services.inventory.connectors.code import read_code_findings

    return read_code_findings(source, token, api)


READER: dict[str, Reader] = {"read": _default_reader}


#: #5286: the repositories named per reason in the run's error.
_NAMED = 3


def unread_error(unread: dict[str, str]) -> str:
    """The run's error for the repositories whose findings were not read whole (pure): ``""`` when none.

    #5286: each reason with its count and the first repositories, most frequent first, so the Sources row
    says what to fix (a permission to grant, a rate limit) rather than a bare count.
    """
    if not unread:
        return ""
    by_reason: dict[str, list[str]] = {}
    for repository, reason in sorted(unread.items()):
        by_reason.setdefault(reason or "not readable", []).append(repository)
    parts = []
    for reason, repositories in sorted(by_reason.items(), key=lambda kv: (-len(kv[1]), kv[0])):
        named = ", ".join(repositories[:_NAMED]) + (", ..." if len(repositories) > _NAMED else "")
        parts.append(f"{reason} on {len(repositories)} ({named})")
    return f"findings of {len(unread)} repository(ies) not readable by the integration: " + "; ".join(parts)


async def sync_provider(db: AsyncSession, provider: str, organization_id: uuid.UUID) -> dict[str, int]:
    """Read every connected integration of *provider* and record its findings; the counts. Commits."""
    from datetime import UTC, datetime

    from app.models.integration import Integration
    from app.services import ctem_code_findings, exposure_finding_inventory, exposure_findings
    from app.services.ctem_signal_sources import excluded_integrations, integration_excluded, platform_connected_ids
    from app.services.integration_tools import _get_token
    from app.services.inventory.connectors.code import token_api

    counts = {"recorded": 0, "closed": 0, "failed": 0}
    spec = ctem_code_findings.spec_of(provider)
    connected = await platform_connected_ids(db, (provider,))
    taken_off = await excluded_integrations(db, organization_id)
    intake = await exposure_findings.intake_states(db)
    # #5219 S4: each integration's "Assets from findings" option (match only unless set to create).
    options = await exposure_finding_inventory.modes(db)
    for integration_id in sorted(connected.get(provider) or set()):
        if integration_excluded(taken_off, provider, SOURCE_KIND, "", integration_id):
            continue
        if not intake.get(str(integration_id).lower(), True):
            continue
        integration = await db.get(Integration, uuid.UUID(integration_id))
        if integration is None:
            continue
        started = datetime.now(UTC).isoformat()
        owner = str(integration.user_id) if integration.user_id else None
        stored = await _get_token(db, integration_id, provider, user_id=owner, integ=integration)
        token, api, reason = token_api(provider, str(stored).strip()) if stored else (None, "", "no credential stored")
        if not token:
            counts["failed"] += 1
            await exposure_findings.record_run(
                db, integration_id, provider, exposure_findings.run_status(started, error=reason or "no token")
            )
            continue
        read = await READER["read"](provider, token, api)
        if read.error:
            logger.info("CTEM %s code findings unread on %s: %s", provider, integration_id, read.error)
            counts["failed"] += 1
            await exposure_findings.record_run(
                db, integration_id, provider, exposure_findings.run_status(started, error=read.error)
            )
            continue
        done = await ctem_code_findings.record_findings(
            db,
            read.findings,
            organization_id=organization_id,
            spec=spec,
            # #4207: a GitLab finding gone from the list while its package is still pinned is not closed.
            software=read.software if spec is ctem_code_findings.GITLAB else None,
            integration_id=integration_id,
            layer_committed=True,
        )
        await db.commit()
        counts["recorded"] += int(done.get("recorded", 0))
        counts["closed"] += int(done.get("closed", 0))
        found = sum(len(items) for items in read.findings.values())
        reconciled = await exposure_finding_inventory.reconcile(
            db,
            organization_id,
            provider,
            integration_id,
            mode=options.get(str(integration_id).lower(), exposure_finding_inventory.MATCH_ONLY),
        )
        await exposure_findings.record_run(
            db,
            integration_id,
            provider,
            exposure_findings.run_status(
                started,
                read=found,
                written=int(done.get("layer_written", found)),
                skipped=int(done.get("layer_skipped", 0)),
                error=str(
                    done.get("error") or done.get("layer_error") or unread_error(read.unread) or reconciled.error
                ),
                reconciled=reconciled.as_run(),
            ),
        )
    return counts


async def _take_slot(provider: str, seconds: int) -> bool:
    try:
        from app.core.redis import redis_client

        client = await redis_client()
        return bool(await client.set(_SLOT_KEY.format(provider=provider), "1", nx=True, ex=seconds))
    except Exception:  # no Redis: no slot, no run (a whole-organization read is too costly every tick)
        return False


async def _keep_slot(provider: str, seconds: int) -> None:
    try:
        from app.core.redis import redis_client

        client = await redis_client()
        await client.set(_SLOT_KEY.format(provider=provider), "1", ex=seconds)
    except Exception:
        logger.debug("CTEM code findings slot not kept: Redis unavailable")


async def _run(provider: str) -> None:
    from app.core.database import async_session
    from app.services.organizations import get_primary

    try:
        async with async_session() as db:
            primary = await get_primary(db)
            if primary is None:
                return
            counts = await sync_provider(db, provider, primary.id)
        if counts["failed"]:
            await _keep_slot(provider, BACKOFF_SECONDS)
        logger.info("CTEM %s code findings sync: %s", provider, counts)
    except Exception:
        await _keep_slot(provider, BACKOFF_SECONDS)
        logger.warning("CTEM %s code findings sync failed", provider, exc_info=True)


async def scheduled_pass(_deadline: float = 0.0) -> list[str]:
    """Start, detached, the findings read of each code provider whose daily slot is free; the providers started."""
    from app.core.config import settings

    if settings.is_copilot_like:
        return []
    started = []
    for provider in PROVIDERS:
        if any(t.get_name() == f"ctem-code-findings:{provider}" and not t.done() for t in _RUNNING):
            continue
        if not await _take_slot(provider, CADENCE_HOURS * 3600):
            continue
        task = asyncio.create_task(_run(provider), name=f"ctem-code-findings:{provider}")
        _RUNNING.add(task)
        task.add_done_callback(_RUNNING.discard)
        started.append(provider)
    return started
