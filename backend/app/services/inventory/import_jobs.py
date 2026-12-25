# SPDX-License-Identifier: Apache-2.0

"""Platform imports of the organization context, run in the background (#5216).

``POST /inventory/import/apply`` read the whole platform inside the HTTP request: the
import dialog waited on a spinner with no progress and no end (a Microsoft Defender for Endpoint
import ran 15+ minutes on 12 Dec 2026). An import is now a job:

* :func:`start` records the job in Redis (one per section and source: a second start answers the
  running one), then hands it to the worker (SAQ ``organization_import_job``) when a worker holds
  the background work, else to a task of this process; the dialog closes at once.
* :func:`run_job` runs :func:`apply_import` (the import the route ran, unchanged) under a hard
  timeout (:data:`IMPORT_TIMEOUT_SECONDS`), writes its progress (``import_progress``) on the job
  every :data:`HEARTBEAT_SECONDS`, then its outcome: done with its counts, or failed with its reason.
  The person who started it gets a notification either way.
* :func:`list_jobs` answers the jobs of the last day, read by the Sources and syncs table. A job
  whose run lock lapsed while it said running (a worker or a pod that died) reads as failed.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.utils import format_exception_message
from app.services import import_progress

logger = logging.getLogger(__name__)

#: A run longer than this is stopped and recorded as failed.
IMPORT_TIMEOUT_SECONDS = 30 * 60
#: How often a running job writes its progress and renews its lock.
HEARTBEAT_SECONDS = 3.0
#: The run lock's life without a renewal: a job whose runner died reads as failed after it.
LOCK_SECONDS = 90
#: The lock's life while the job waits for a worker slot (a busy queue is not a dead runner).
QUEUE_LOCK_SECONDS = 15 * 60
#: How long a finished job stays listed.
KEEP_SECONDS = 24 * 3600
#: The notification source of a finished import (``notification_feed``).
NOTIFICATION_SOURCE = "organization_import"
#: The page a notification of an import opens: the Sources and syncs table.
SOURCES_ROUTE = "/ctem/inventory/sources"

QUEUED, RUNNING, DONE, FAILED = "queued", "running", "done", "failed"
ACTIVE_STATES = frozenset({QUEUED, RUNNING})

TIMEOUT_ERROR = f"The import passed its limit of {IMPORT_TIMEOUT_SECONDS // 60} minutes and was stopped."
INTERRUPTED_ERROR = "The import stopped before its end (the server running it restarted). Start it again."

#: Why a run failed, as a code the UI words in each language (UX r1 B4 on #5221); ``error`` keeps the detail.
ERROR_TIMEOUT, ERROR_INTERRUPTED, ERROR_UNREACHABLE, ERROR_REFUSED, ERROR_UNEXPECTED = (
    "timeout",
    "interrupted",
    "unreachable",
    "refused",
    "unexpected",
)
#: Words of a connection failure in an integration's error message (``integrations.http`` and the clients).
_UNREACHABLE_HINTS = (
    "could not connect",
    "unreachable",
    "timed out",
    "connection refused",
    "name or service not known",
)
#: The internal parts of an integration's message a person never reads: its prefix and the operation it ran.
_INTERNAL_PARTS = (
    re.compile(r"\b(?:error|exception)\s*:\s*", re.IGNORECASE),
    re.compile(r"\s+while trying to [^\u2014.]*", re.IGNORECASE),
)

_PREFIX = "copilot:org_import"
_INDEX = f"{_PREFIX}:index"


class ImportRefusedError(Exception):
    """An import the API answers with *status* and *detail* (an unreadable platform, a profile saved meanwhile)."""

    def __init__(self, status: int, detail: str) -> None:
        super().__init__(detail)
        self.status = status
        self.detail = detail


@dataclass
class ImportOutcome:
    """What one import did: its plan, the profile revision it started from, whether it saved, and its counts."""

    plan: Any
    based_on_revision: int | None
    applied: bool = False
    version: int | None = None
    rows_written: int = 0

    def counts(self) -> dict[str, Any]:
        plan = self.plan
        removed = len(plan.gone) - len(plan.gone_kept) if plan.remove_gone else 0
        result: dict[str, Any] = {
            "applied": self.applied,
            "version": self.version,
            "read": plan.read,
            "new": len(plan.new),
            "updated": len(plan.updated),
            "unchanged": len(plan.unchanged),
            "skipped": len(plan.skipped),
            "removed": max(0, removed) + len(plan.superseded),
            "rows_written": self.rows_written,
        }
        warning = plan.software_error
        if warning:
            # Devices imported, their software not read: said, never a silent zero (#1251).
            # #5219: no findings ride an import; each findings source has its own reader.
            result["warning"] = str(warning)[:500]
        return result


async def apply_import(
    db: AsyncSession,
    admin: Any,
    *,
    section: str,
    source: str,
    filters: dict[str, Any],
    batch_type: str = "",
    remove_gone: bool = False,
    revision: int | None = None,
    sync_id: str = "",
) -> ImportOutcome:
    """Import one section from one platform and save it (#11780; the route's body before #5216); commits.

    The source is read whole, page by page (#3923). An unreadable platform is :class:`ImportRefusedError`
    422 with its reason, nothing saved; another save since *revision* (when given) is 409 (#5187).
    """
    from app.services.audit import log_audit
    from app.services.inventory import platform_import as imp
    from app.services.organization import profile as org_context

    plan, version = await imp.preview_import(
        db,
        user_id=admin.id,
        section=section,
        source=source,
        filters=filters,
        batch_type=batch_type,
        remove_gone=remove_gone,
        sync_id=sync_id,
    )
    # The records' first-touch import (#1543) lands whatever the answer below.
    await db.commit()
    if plan.error:
        raise ImportRefusedError(422, plan.error)
    if revision is not None and revision != (version or 0):
        raise ImportRefusedError(409, "The profile changed while importing. Import again.")
    outcome = ImportOutcome(plan=plan, based_on_revision=version)
    if plan.on_records:
        # Assets and asset groups (#1543): row writes on the records, no profile version, no 5,000 cap.
        written = await imp.apply_record_import(db, plan, actor=f"import:{admin.id}") if plan.has_writes else 0
        # #5219: the software only; findings come from their own readers, never from an import.
        changed = await imp.store_endpoint_software(db, plan, user_id=admin.id) if plan.software else 0
        await log_audit(
            db,
            user=admin,
            action="update",
            entity_type="organization_context",
            entity_id=str(plan.organization_id),
            entity_name=plan.section,
            summary=imp.provenance(plan, filters)[imp.SECTION_FIELD[plan.section]]["basis"],
            details={"section": plan.section, "source": plan.source, "rows_written": written},
        )
        await db.commit()
        outcome.applied = bool(written or changed)
        outcome.rows_written = written
        return outcome
    removes = plan.remove_gone and len(plan.gone) > len(plan.gone_kept)
    if not (plan.new or plan.updated or removes) or plan.profile is None:
        if plan.software:
            # An endpoint source (#1251): only the software changed (a re-run with new versions).
            changed = await imp.store_endpoint_software(db, plan, user_id=admin.id)
            await db.commit()
            outcome.applied = bool(changed)
        return outcome
    try:
        saved = await org_context.save_version(
            db, plan.profile, source="import", author_user_id=admin.id, sources=imp.provenance(plan, filters)
        )
        if plan.software:
            await imp.store_endpoint_software(db, plan, user_id=admin.id)
        await db.commit()
    except IntegrityError:
        await db.rollback()
        raise ImportRefusedError(409, "Another save came in at the same time. Reload and import again.") from None
    outcome.applied = True
    outcome.version = saved.version
    return outcome


# ── The job record (Redis) ───────────────────────────────────────────────


def _slot(section: str, source: str) -> str:
    return f"{section}:{source}"


def _job_key(section: str, source: str) -> str:
    return f"{_PREFIX}:job:{_slot(section, source)}"


def _lock_key(section: str, source: str) -> str:
    return f"{_PREFIX}:lock:{_slot(section, source)}"


def _now() -> str:
    return datetime.now(UTC).isoformat()


async def _redis() -> Any:
    from app.core.redis import redis_client

    return await redis_client()


async def _read(redis: Any, section: str, source: str) -> dict[str, Any] | None:
    raw = await redis.get(_job_key(section, source))
    if raw is None:
        return None
    try:
        value = json.loads(raw.decode() if isinstance(raw, bytes) else raw)
    except (TypeError, ValueError):
        return None
    return value if isinstance(value, dict) else None


async def _write(redis: Any, job: dict[str, Any], *, ttl: int | None = None) -> None:
    await redis.set(_job_key(job["section"], job["source"]), json.dumps(job), ex=ttl or KEEP_SECONDS)


def public(job: dict[str, Any]) -> dict[str, Any]:
    """The job as the API answers it: never its filters' raw values beyond what the table shows."""
    keys = ("id", "section", "source", "state", "sync_id", "queued_at", "started_at", "ended_at", "progress")
    answer = {key: job.get(key) for key in keys}
    answer["result"] = job.get("result") or None
    answer["error"] = job.get("error") or None
    answer["error_code"] = (job.get("error_code") or ERROR_UNEXPECTED) if job.get("state") == FAILED else None
    answer["started_by_email"] = job.get("started_by_email") or None
    return answer


async def _settled(redis: Any, job: dict[str, Any]) -> dict[str, Any]:
    """*job* as it stands: one that says queued or running with no live run lock ended failed (interrupted)."""
    if job.get("state") not in ACTIVE_STATES:
        return job
    if await redis.exists(_lock_key(job["section"], job["source"])):
        return job
    job = {
        **job,
        "state": FAILED,
        "error": INTERRUPTED_ERROR,
        "error_code": ERROR_INTERRUPTED,
        "ended_at": job.get("ended_at") or _now(),
    }
    await _write(redis, job)
    return job


async def list_jobs() -> list[dict[str, Any]]:
    """The import jobs of the last day, newest first; ``[]`` when Redis cannot be read."""
    try:
        redis = await _redis()
        slots = sorted(s.decode() if isinstance(s, bytes) else str(s) for s in await redis.smembers(_INDEX))
        jobs: list[dict[str, Any]] = []
        for slot in slots:
            section, _, source = slot.partition(":")
            job = await _read(redis, section, source)
            if job is None:
                await redis.srem(_INDEX, slot)
                continue
            jobs.append(public(await _settled(redis, job)))
    except Exception as exc:
        logger.warning("Organization import jobs unreadable: %s", format_exception_message(exc))
        return []
    return sorted(jobs, key=lambda j: str(j.get("queued_at") or ""), reverse=True)


async def start(
    admin: Any,
    *,
    section: str,
    source: str,
    filters: dict[str, Any],
    batch_type: str = "",
    remove_gone: bool = False,
    sync_id: str = "",
) -> tuple[dict[str, Any], bool]:
    """Start the import of *section* from *source* as *admin*: ``(job, started)``.

    *sync_id* is the sync this import runs (#5308, :func:`save_import_sync`): its rows carry it and the run is
    recorded on it, so the import stays listed and editable to a schedule.

    A run of the same section and source already queued or running is answered as is, ``started`` False:
    two runs of one source never overlap. Raises :class:`ImportRefusedError` 503 when Redis cannot be written.
    """
    try:
        redis = await _redis()
        job_id = str(uuid.uuid4())
        if not await redis.set(_lock_key(section, source), job_id, nx=True, ex=QUEUE_LOCK_SECONDS):
            running = await _read(redis, section, source)
            if running is not None and running.get("state") in ACTIVE_STATES:
                return public(running), False
            # A lock with no live job behind it (a start cut between its two writes): taken over.
            await redis.set(_lock_key(section, source), job_id, ex=QUEUE_LOCK_SECONDS)
        job = {
            "id": job_id,
            "section": section,
            "source": source,
            "state": QUEUED,
            "filters": filters,
            "batch_type": batch_type,
            "remove_gone": remove_gone,
            "sync_id": sync_id,
            "started_by": str(admin.id),
            "started_by_email": getattr(admin, "email", None),
            "queued_at": _now(),
            "started_at": None,
            "ended_at": None,
            "progress": None,
            "result": None,
            "error": None,
            "error_code": None,
        }
        await _write(redis, job)
        await redis.sadd(_INDEX, _slot(section, source))
    except ImportRefusedError:
        raise
    except Exception as exc:
        logger.warning("Organization import not started: %s", format_exception_message(exc))
        raise ImportRefusedError(503, "The import could not be started. Try again in a moment.") from None
    await _dispatch(job)
    return public(job), True


async def retry(admin: Any, *, section: str, source: str) -> tuple[dict[str, Any], bool]:
    """Start again the last import of *section* from *source*, with its filters and choices (#5216 Retry).

    :class:`ImportRefusedError` 404 when no import of it is recorded (the last day's only).
    """
    try:
        last = await _read(await _redis(), section, source)
    except Exception as exc:
        logger.warning("Organization import not read for a retry: %s", format_exception_message(exc))
        last = None
    if last is None:
        raise ImportRefusedError(404, "No recent import of this source to run again. Start it from Import.")
    return await start(
        admin,
        section=section,
        source=source,
        filters=last.get("filters") or {},
        batch_type=last.get("batch_type") or "",
        remove_gone=bool(last.get("remove_gone")),
        sync_id=str(last.get("sync_id") or ""),
    )


async def forget(section: str, source: str) -> bool:
    """Drop the ended import of *section* from *source*, its record and its index entry: ``True`` when one was dropped.

    Called when the sync it ran is deleted (#5919): the Sources and syncs table lists every import of the last day
    that matches no row, so a kept job would draw the deleted sync's row back, in its last state. A queued or running
    import is left alone (its run ends and is listed as any other); a Redis error is logged, never raised.
    """
    try:
        redis = await _redis()
        job = await _read(redis, section, source)
        if job is not None and (await _settled(redis, job)).get("state") in ACTIVE_STATES:
            return False
        await redis.delete(_job_key(section, source))
        await redis.srem(_INDEX, _slot(section, source))
    except Exception as exc:
        logger.warning("Organization import of a deleted sync not forgotten: %s", format_exception_message(exc))
        return False
    return job is not None


async def _dispatch(job: dict[str, Any]) -> None:
    """Hand *job* to the worker when one holds the background work (#4191), else to a task of this process."""
    from app.services.background_role import web_runs_background_work

    if not await web_runs_background_work():
        try:
            from saq import Job

            from app.services.kb_helpers import _ENQUEUE_TIMEOUT_SECONDS
            from app.worker import queue

            await asyncio.wait_for(
                queue.enqueue(
                    Job(
                        function="organization_import_job",
                        kwargs={"job_id": job["id"], "section": job["section"], "source": job["source"]},
                        key=f"organization-import-{job['id']}",
                        timeout=IMPORT_TIMEOUT_SECONDS + 120,
                    )
                ),
                timeout=_ENQUEUE_TIMEOUT_SECONDS,
            )
            return
        except Exception as exc:  # the worker queue refused: this process runs it, never a lost import
            logger.warning("Organization import %s not queued, run here: %s", job["id"], format_exception_message(exc))
    _spawn(run_job(job["id"], job["section"], job["source"]))


_TASKS: set[asyncio.Task[None]] = set()


def _spawn(coro: Any) -> None:
    task = asyncio.get_running_loop().create_task(coro, name="organization-import")
    _TASKS.add(task)
    task.add_done_callback(_TASKS.discard)


# ── The run ────────────────────────────────────────────────────────────────


async def _heartbeat(job: dict[str, Any], progress: import_progress.Progress) -> None:
    """Write the run's progress on the job and renew its lock until cancelled; a failed write is retried."""
    while True:
        await asyncio.sleep(HEARTBEAT_SECONDS)
        try:
            redis = await _redis()
            job["progress"] = progress.as_dict()
            await _write(redis, job)
            await redis.expire(_lock_key(job["section"], job["source"]), LOCK_SECONDS)
        except Exception as exc:
            logger.debug("Organization import progress not written: %s", format_exception_message(exc))


async def _admin(db: AsyncSession, user_id: str) -> Any:
    from app.models.user import User

    user = await db.get(User, uuid.UUID(user_id))
    if user is None or not user.is_active or not user.is_admin:
        raise ImportRefusedError(403, "The administrator who started this import can no longer run it.")
    return user


async def _run(job: dict[str, Any]) -> dict[str, Any]:
    from app.core.database import async_session

    async with async_session() as db:
        admin = await _admin(db, job["started_by"])
        outcome = await apply_import(
            db,
            admin,
            section=job["section"],
            source=job["source"],
            filters=job.get("filters") or {},
            batch_type=job.get("batch_type") or "",
            remove_gone=bool(job.get("remove_gone")),
            sync_id=str(job.get("sync_id") or ""),
        )
        counts = outcome.counts()
        await _record_on_sync(db, job, counts)
        return counts


async def _record_on_sync(db: AsyncSession, job: dict[str, Any], counts: dict[str, Any]) -> None:
    """Write the run on the sync it ran (#5308): its last run and result, as a scheduled run writes them."""
    raw = str(job.get("sync_id") or "")
    if not raw:
        return
    from app.models.organization_profile import OrganizationContextSync
    from app.services.inventory.sync import OWED_FIELDS

    try:
        sync = await db.get(OrganizationContextSync, uuid.UUID(raw))
    except ValueError:
        return
    if sync is None:
        return
    sync.last_run_at = datetime.now(UTC)
    previous = sync.last_result if isinstance(sync.last_result, dict) else {}
    sync.last_result = {
        # #6607: an import takes no recheck: those the last run left owed wait for the next scheduled one.
        **{key: previous[key] for key in OWED_FIELDS if previous.get(key)},
        "added": counts.get("new", 0),
        "updated": counts.get("updated", 0),
        "removed": counts.get("removed", 0),
        "version": counts.get("version"),
        "error": None,
        "rows_written": counts.get("rows_written", 0),
    }
    await db.commit()


async def save_import_sync(
    db: AsyncSession,
    admin: Any,
    *,
    section: str,
    source: str,
    filters: dict[str, Any],
    batch_type: str = "",
    remove_gone: bool = False,
) -> str:
    """The sync an import runs (#5308): there is no import outside a sync; commits; ``""`` for a section no sync keeps.

    An inbound sync of the same section, source, filters and batch type is reused whatever its schedule, so an
    import run again never lists a second line. Otherwise a new sync with the schedule Once is saved by *admin*:
    listed in Sources, editable to a schedule, deletable like any other. Its ``next_run_at`` stays empty: this
    job runs it, the scheduler never runs it a second time.
    """
    from sqlalchemy import select

    from app.models.organization_profile import OrganizationContextSync
    from app.services.inventory import sync as osync

    if section not in osync.SYNCABLE_SECTIONS:
        return ""
    rows = (
        (
            await db.execute(
                select(OrganizationContextSync).where(
                    OrganizationContextSync.section == section,
                    OrganizationContextSync.source == source,
                    OrganizationContextSync.direction == "inbound",
                )
            )
        )
        .scalars()
        .all()
    )
    for row in rows:
        if (row.filters or {}) == (filters or {}) and (row.batch_type or "") == (batch_type or ""):
            return str(row.id)
    # The id is set here, not at the flush: the job records it before the row is read back.
    sync = OrganizationContextSync(id=uuid.uuid4())
    try:
        osync.define(
            sync,
            owner_id=admin.id,
            section=section,
            source=source,
            filters=filters,
            batch_type=batch_type,
            remove_gone=remove_gone,
            frequency=osync.ONCE,
            direction="inbound",
        )
    except osync.SyncRefusedError as exc:
        raise ImportRefusedError(422, str(exc)) from None
    sync.next_run_at = None
    db.add(sync)
    await db.commit()
    return str(sync.id)


def readable_detail(message: str) -> str:
    """*message* without the parts a person never reads: an ``Error:`` prefix, the operation an integration ran."""
    text = message.strip()
    for part in _INTERNAL_PARTS:
        text = part.sub("", text).strip()
    return text


def failure_code(exc: BaseException) -> str:
    """The code of a failed run's reason: timeout, refused (the API's own refusal), unreachable, else unexpected."""
    if isinstance(exc, TimeoutError):
        return ERROR_TIMEOUT
    message = (exc.detail if isinstance(exc, ImportRefusedError) else format_exception_message(exc) or "").lower()
    if isinstance(exc, ConnectionError) or any(hint in message for hint in _UNREACHABLE_HINTS):
        return ERROR_UNREACHABLE
    if isinstance(exc, ImportRefusedError):
        return ERROR_REFUSED
    return ERROR_UNEXPECTED


def failure_text(exc: BaseException) -> str:
    """The detail of a failed run, shown in a tooltip: the API's own words, else the error's message (#5221 B4:
    never the exception's class, never the operation an integration ran)."""
    if isinstance(exc, ImportRefusedError):
        return readable_detail(exc.detail)[:1000]
    if isinstance(exc, TimeoutError):
        return TIMEOUT_ERROR
    return readable_detail(format_exception_message(exc) or "")[:1000]


async def run_job(job_id: str, section: str, source: str, *, timeout: float = IMPORT_TIMEOUT_SECONDS) -> None:
    """Run the job *job_id* of *section* from *source* to its end; never raises but a cancellation."""
    try:
        redis = await _redis()
        job = await _read(redis, section, source)
    except Exception as exc:
        logger.error("Organization import %s unreadable: %s", job_id, format_exception_message(exc))
        return
    if job is None or job.get("id") != job_id or job.get("state") not in ACTIVE_STATES:
        return
    progress = import_progress.Progress()
    token = import_progress.CURRENT.set(progress)
    job.update(state=RUNNING, started_at=_now(), progress=progress.as_dict())
    began = time.monotonic()
    beat: asyncio.Task[None] | None = None
    try:
        await _write(redis, job)
        beat = asyncio.create_task(_heartbeat(job, progress))
        result = await asyncio.wait_for(_run(job), timeout=timeout)
        result["duration_seconds"] = round(time.monotonic() - began)
        job.update(state=DONE, result=result, error=None)
    except asyncio.CancelledError:
        job.update(state=FAILED, error=INTERRUPTED_ERROR, error_code=ERROR_INTERRUPTED)
        raise
    except Exception as exc:
        if not isinstance(exc, ImportRefusedError):
            logger.error("Organization import %s failed: %s", job_id, format_exception_message(exc), exc_info=True)
        job.update(
            state=FAILED,
            error=failure_text(exc),
            error_code=failure_code(exc),
            result={"duration_seconds": round(time.monotonic() - began)},
        )
    finally:
        import_progress.CURRENT.reset(token)
        if beat is not None:
            beat.cancel()
            await asyncio.wait([beat])
        job.update(ended_at=_now(), progress=progress.as_dict())
        await _finish(redis, job)


async def _finish(redis: Any, job: dict[str, Any]) -> None:
    """Record the outcome, free the lock, tell the person who started it. Never raises."""
    try:
        await _write(redis, job)
        lock = _lock_key(job["section"], job["source"])
        held = await redis.get(lock)
        if (held.decode() if isinstance(held, bytes) else held) == job["id"]:
            await redis.delete(lock)
    except Exception as exc:
        logger.warning("Organization import %s outcome not recorded: %s", job["id"], format_exception_message(exc))
    await notify(job)


def notification_text(job: dict[str, Any]) -> tuple[str, str]:
    """The title and the summary of a finished job's notification (pure)."""
    from app.services.inventory.sources import display_name

    platform = display_name(job["source"])
    if job.get("state") == DONE:
        result = job.get("result") or {}
        summary = (
            f"{result.get('new', 0)} new, {result.get('updated', 0)} updated, "
            f"{result.get('removed', 0)} removed, {result.get('skipped', 0)} skipped"
        )
        if result.get("warning"):
            summary += f". {result['warning']}"
        return f"Import from {platform} done", summary[:1000]
    return f"Import from {platform} failed", str(job.get("error") or "")[:1000]


async def notify(job: dict[str, Any]) -> None:
    """A notification in the bell of the person who started *job*, pushed to their open pages. Never raises."""
    from app.core.database import async_session
    from app.models.activity import Activity
    from app.services.mobile_push import queue_push

    try:
        user_id = uuid.UUID(str(job.get("started_by")))
        title, summary = notification_text(job)
        async with async_session() as db:
            activity = Activity(
                user_id=user_id,
                activity_type="notification",
                title=title[:500],
                summary=summary,
                extra_data={
                    "notification_source": NOTIFICATION_SOURCE,
                    "job_id": job["id"],
                    "section": job["section"],
                    "source": job["source"],
                    "state": job.get("state"),
                    "path": SOURCES_ROUTE,
                },
            )
            db.add(activity)
            await db.flush()
            queue_push(db, user_id=user_id, ref_kind="activity", ref_id=activity.id)
            await db.commit()
        redis = await _redis()
        await redis.publish(f"activity:{user_id}", json.dumps({"type": "notification", "source": NOTIFICATION_SOURCE}))
    except Exception as exc:
        logger.warning(
            "Organization import %s: notification not sent: %s", job.get("id"), format_exception_message(exc)
        )
