# SPDX-License-Identifier: Apache-2.0

"""The findings readers of the code sources (GitHub, GitLab), apart from every inventory sync (#5219).

The repository asset sync (``organization_context_code.read_repositories``) reads repositories and their
dependencies only. The open findings of a code source are read here, on their own daily schedule, with each
connected integration's own credential, whether or not a repository sync is configured:

- GitHub: the open Dependabot, code scanning and secret scanning (#6860) alerts of every repository the
  integration reaches, keyed by the repository's full name (the asset key its webhook deliveries write, so a read
  alert and a delivered one are the same finding); each list is read, reported and closed on its own;
- GitLab: the vulnerabilities of each project's dependency list (GitLab Ultimate), keyed by the project id.

Each integration's run (started, read, written, skipped, error) is kept on its intake row
(``exposure_findings.record_run``), so the Sources row says what the reader did. A repository whose findings
were not read whole keeps its stored findings (never closed); a refused listing is the run's error.

#5342: an administrator reads one integration now (``start_read_now``: ``POST
/exposure-findings/intake/{integration_id}/read-now`` and the ``run_ctem_findings_reader`` tool), through the
daily read's code path. One read of a provider runs at a time across processes: the running lock
(``ctem:code-findings:running:<provider>``, Redis) is taken by the daily read and by a read-now alike; a
read-now while it is held is refused with the running job, a daily read while it is held is retried an hour later.
"""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

#: The code providers read here.
PROVIDERS: tuple[str, ...] = ("github", "gitlab")
SOURCE_KIND = "sync"
CADENCE_HOURS = 24
BACKOFF_SECONDS = 3600
_SLOT_KEY = "ctem:code-findings:{provider}"
#: #5342: held while a read of the provider runs (daily or read-now), the running job as its value.
_RUN_LOCK_KEY = "ctem:code-findings:running:{provider}"
#: The lock outlives no read: released at its end, expired after this many seconds if its process died.
RUN_LOCK_SECONDS = 3 * 3600
_RUNNING: set[asyncio.Task[Any]] = set()


class ReadNowRefusedError(Exception):
    """#5342: why a read-now did not start: the HTTP status it maps to, and the running job on a 409 lock."""

    def __init__(self, status: int, message: str, job: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.status = status
        self.message = message
        self.job = job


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
    return f"findings of {len(unread)} repository(ies) not readable by the integration: {reasons(unread)}"


def reasons(unread: dict[str, str]) -> str:
    """Each reason of *unread* with its count and its first repositories, most frequent first (pure)."""
    by_reason: dict[str, list[str]] = {}
    for repository, reason in sorted(unread.items()):
        by_reason.setdefault(reason or "not readable", []).append(repository)
    parts = []
    for reason, repositories in sorted(by_reason.items(), key=lambda kv: (-len(kv[1]), kv[0])):
        named = ", ".join(repositories[:_NAMED]) + (", ..." if len(repositories) > _NAMED else "")
        parts.append(f"{reason} on {len(repositories)} ({named})")
    return "; ".join(parts)


def gap_items(unread: dict[str, str], permission: str) -> list[dict[str, Any]]:
    """#6860: *unread* (repository: reason code) as the source's row words it, most frequent reason first (pure)."""
    by_reason: dict[str, list[str]] = {}
    for repository, reason in sorted(unread.items()):
        by_reason.setdefault(reason, []).append(repository)
    return [
        {
            "reason": reason,
            "count": len(repositories),
            "names": repositories[:_NAMED],
            **({"permission": permission} if reason == "permission" else {}),
        }
        for reason, repositories in sorted(by_reason.items(), key=lambda kv: (-len(kv[1]), kv[0]))
    ]


async def sync_provider(
    db: AsyncSession, provider: str, organization_id: uuid.UUID, *, only: str | None = None
) -> dict[str, int]:
    """Read every connected integration of *provider* (*only*: that one integration, #5342) and record its
    findings; the counts. Commits."""
    from app.models.integration import Integration
    from app.services import ctem_code_findings, exposure_finding_inventory, exposure_findings
    from app.services.ctem_signal_sources import excluded_integrations, integration_excluded, platform_connected_ids
    from app.services.integration_tools import _get_token
    from app.services.inventory.connectors.code import SECRET_SCANNING, SECRET_SCANNING_PERMISSION, token_api

    counts = {"recorded": 0, "closed": 0, "failed": 0}
    connected = await platform_connected_ids(db, (provider,))
    taken_off = await excluded_integrations(db, organization_id)
    intake = await exposure_findings.intake_states(db)
    # #5219 S4: each integration's "Assets from findings" option (match only unless set to create).
    options = await exposure_finding_inventory.modes(db)
    # #6860: the last run of each integration, read before this pass overwrites it: a routing cut short is continued.
    previous = await exposure_findings.last_runs(db)
    for integration_id in sorted(connected.get(provider) or set()):
        if only and str(integration_id).lower() != only.lower():
            continue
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
        gaps = {SECRET_SCANNING: gap_items(read.secrets_unread, SECRET_SCANNING_PERMISSION)}
        found = sum(len(items) for items in read.findings.values())
        resume = exposure_findings.resume_point(previous.get(str(integration_id).lower()))
        resume_from = resume.isoformat() if resume is not None else ""
        progress = {"routed": 0}

        async def _batch(
            routed: int,
            _iid: str = integration_id,
            _started: str = started,
            _found: int = found,
            _resume: str = resume_from,
            _gaps: dict[str, list[dict[str, Any]]] = gaps,
            _progress: dict[str, int] = progress,
        ) -> None:
            _progress["routed"] = routed
            status = exposure_findings.run_status(
                _started, read=_found, running=True, routed=routed, resume_from=_resume, gaps=_gaps
            )
            await exposure_findings.record_run(db, _iid, provider, status)

        written = skipped = 0
        error = ""
        cut = False
        # #6860: one record per spec of the source, each closing only what its own lists were read for.
        for spec in ctem_code_findings.specs_of(provider):
            findings, covers = ctem_code_findings.of_spec(read, spec)
            done = await ctem_code_findings.record_findings(
                db,
                findings,
                organization_id=organization_id,
                spec=spec,
                # #4207: a GitLab finding gone from the list while its package is still pinned is not closed.
                software=read.software if spec is ctem_code_findings.GITLAB else None,
                integration_id=integration_id,
                layer_committed=True,
                batch_size=spec.batch_size,
                on_batch=_batch,
                resume_after=resume,
                covers=covers,
            )
            if done.get("error"):
                await db.rollback()
                cut = cut or bool(progress["routed"])
            else:
                await db.commit()
            counts["recorded"] += int(done.get("recorded", 0))
            counts["closed"] += int(done.get("closed", 0))
            written += int(done.get("layer_written", sum(len(items) for items in findings.values())))
            skipped += int(done.get("layer_skipped", 0))
            error = error or str(done.get("error") or done.get("layer_error") or "")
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
                written=written,
                skipped=skipped,
                error=error or unread_error(read.unread) or reconciled.error,
                reconciled=reconciled.as_run(),
                # #6860: a routing cut by an error keeps what its batches did, and the next read continues it.
                routed=progress["routed"] if cut else None,
                resume_from=resume_from if cut else "",
                gaps=gaps,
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


def _job(provider: str, integration_id: str, trigger: str, actor: str) -> dict[str, Any]:
    return {
        "job_id": str(uuid.uuid4()),
        "provider": provider,
        "integration_id": integration_id,
        "trigger": trigger,
        "actor": actor,
        "started_at": datetime.now(UTC).isoformat(),
        "state": "running",
    }


async def _take_run_lock(provider: str, job: dict[str, Any]) -> tuple[bool, dict[str, Any] | None]:
    """Take the provider's running lock for *job*: ``(True, None)``, or ``(False, the running job)`` when held."""
    try:
        from app.core.redis import redis_client

        client = await redis_client()
        key = _RUN_LOCK_KEY.format(provider=provider)
        if await client.set(key, json.dumps(job), nx=True, ex=RUN_LOCK_SECONDS):
            return True, None
        raw = await client.get(key)
    except Exception as exc:
        raise ReadNowRefusedError(503, "The findings read cannot start: Redis is unavailable") from exc
    try:
        running = json.loads(raw) if raw else None
    except (TypeError, ValueError):
        running = None
    return False, running if isinstance(running, dict) else {"provider": provider, "state": "running"}


async def _release_run_lock(provider: str, job_id: str) -> None:
    try:
        from app.core.redis import redis_client

        client = await redis_client()
        key = _RUN_LOCK_KEY.format(provider=provider)
        raw = await client.get(key)
        if raw and json.loads(raw).get("job_id") == job_id:
            await client.delete(key)
    except Exception:
        logger.debug("CTEM code findings running lock not released: Redis unavailable")


async def _run(provider: str, job: dict[str, Any] | None = None) -> None:
    """One read of *provider*: the daily read (no *job*: it takes the running lock) or a read-now holding it."""
    from app.core.database import async_session
    from app.services.organizations import get_primary

    scheduled = job is None
    if job is None:
        job = _job(provider, "", "schedule", "")
        try:
            held, running = await _take_run_lock(provider, job)
        except ReadNowRefusedError:
            held, running = False, None
        if not held:
            # A read-now runs (or Redis is gone): the daily read comes back an hour later.
            await _keep_slot(provider, BACKOFF_SECONDS)
            logger.info("CTEM %s code findings sync skipped: a read runs (%s)", provider, running)
            return
    try:
        async with async_session() as db:
            primary = await get_primary(db)
            if primary is None:
                return
            counts = await sync_provider(db, provider, primary.id, only=job.get("integration_id") or None)
        if counts["failed"] and scheduled:
            await _keep_slot(provider, BACKOFF_SECONDS)
        logger.info("CTEM %s code findings sync (%s): %s", provider, job["trigger"], counts)
    except Exception:
        if scheduled:
            await _keep_slot(provider, BACKOFF_SECONDS)
        logger.warning("CTEM %s code findings sync failed", provider, exc_info=True)
    finally:
        await _release_run_lock(provider, job["job_id"])


async def start_read_now(db: AsyncSession, integration_id: uuid.UUID, *, trigger: str, actor: str) -> dict[str, Any]:
    """#5342: start, detached, the findings read of one integration now; the job. Raises ``ReadNowRefusedError``.

    The daily read's code path (``sync_provider`` for that integration alone), its run recorded on the
    intake row as the daily read records it. Refused: an unknown integration (404), a provider no reader reads
    (400), an intake switched off or an integration taken off this source (409), a read of the provider running
    (409, with its job), no Redis (503).
    """
    from app.models.integration import Integration
    from app.services import exposure_findings
    from app.services.ctem_signal_sources import excluded_integrations, integration_excluded, platform_connected_ids
    from app.services.organizations import get_primary

    integration = await db.get(Integration, integration_id)
    if integration is None:
        raise ReadNowRefusedError(404, "Integration not found")
    provider = str(integration.provider)
    if provider not in PROVIDERS:
        raise ReadNowRefusedError(
            400, f"No findings reader reads a {provider} integration (only {', '.join(PROVIDERS)})"
        )
    connected = await platform_connected_ids(db, (provider,))
    if str(integration_id).lower() not in {str(i).lower() for i in connected.get(provider) or set()}:
        raise ReadNowRefusedError(409, "This integration is not connected: connect it to read its findings")
    states = await exposure_findings.intake_states(db)
    if not states.get(str(integration_id).lower(), True):
        raise ReadNowRefusedError(409, "This integration's intake is off: switch it on to read its findings")
    # The daily read skips an integration taken off this source: a read-now would record nothing (#5343 review).
    primary = await get_primary(db)
    taken_off = await excluded_integrations(db, primary.id) if primary is not None else {}
    if integration_excluded(taken_off, provider, SOURCE_KIND, "", str(integration_id)):
        raise ReadNowRefusedError(
            409, "This integration is taken off the code findings source: put it back to read its findings"
        )
    job = _job(provider, str(integration_id), trigger, actor)
    held, running = await _take_run_lock(provider, job)
    if not held:
        raise ReadNowRefusedError(409, f"A findings read of {provider} is running", job=running)
    task = asyncio.create_task(_run(provider, job), name=f"ctem-code-findings:{provider}:read-now")
    _RUNNING.add(task)
    task.add_done_callback(_RUNNING.discard)
    return job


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
