# SPDX-License-Identifier: Apache-2.0

"""Scheduled syncs of the organization profile sections from the platforms (#11913).

A sync is an import of ``organization_context_import`` (one section, one
platform, its filters, batch type and removal policy) saved with a schedule:
once (#5308: queued at save, run once, then listed with no next run until it
is run or saved again), hourly, daily or weekly at a time in a time zone. The assignment scheduler tick
runs the due ones (:func:`run_due_syncs`, no new daemon); section ``all`` is
the global schedule that runs every other enabled sync in order.

Rules:

- schedulable sections are the import's only (:data:`SYNCABLE_SECTIONS`):
  never a typed field such as the name, sector, regions, size or currency;
- a run reads with the token of the administrator who saved the sync; an
  owner gone, no longer an administrator, or whose platform token is missing
  pauses the sync with its reason (``paused_reason``) until it is saved again;
- a run saves a new profile version only when something changed, with the
  provenance of the import plus the sync that wrote it; rows typed by hand
  are never overwritten (the import's merge rules);
- a Redis lock per sync: two runs of one sync never overlap; a live run keeps
  its lock alive (#4329), a run of a worker that died lets it expire within
  :data:`LOCK_SECONDS`, and a tick that finds it held tries again soon;
- a run cut by a worker shutdown (#4329: a cancellation, a closed connection)
  is never recorded as an ordinary failure: it is retried within the hour;
- #6358: the inventory a run wrote is committed before its signal side (a checkpoint), which frees
  the organization's asset lock and survives a worker stop; the signal side runs under a wall
  budget (:data:`RECHECK_WALL_SECONDS`), shared between the rechecks due (#6607), and what it leaves
  stays owed to the next run (:data:`OWED_FIELDS`); a cut never
  spends the retry budget, and a repeating sync with no finished run for too long is run again
  (:func:`overdue`), at a worker's start too;
- an audit log entry for each run that changed the profile or failed;
- no model call.
"""

from __future__ import annotations

import asyncio
import contextvars
import logging
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.failures import PASSING, FailureKind, kind_of
from app.core.utils import format_exception_message
from app.models.organization_profile import OrganizationContextSync
from app.models.user import User

logger = logging.getLogger(__name__)

#: The global schedule's section: it runs every other enabled sync in order.
ALL_SECTIONS = "all"
#: The sections a sync may keep up to date: the import's, never a typed field.
#: ``pirs`` is no longer one (#2435): the Intelligence policy reads every OpenCTI's PIRs in the background.
SYNCABLE_SECTIONS: tuple[str, ...] = ("assets", "asset_groups", "software", "primary_assets")
#: Where each section's syncs are configured (#1134 S2, Sam 22 Nov 2026): the business profile
#: in Settings > Organization, the inventory in CTEM > Inventory. The global ``all`` schedule is in both.
#: Primary assets (``primary_assets``) are an Inventory source since they moved to Inventory > Business
#: (#1690): their OpenCRQ sync is listed next to the asset sources (Sam, 24 Nov 2026).
SECTION_SCOPES: dict[str, tuple[str, ...]] = {
    "profile": (),
    "inventory": ("assets", "asset_groups", "software", "primary_assets"),
}
#: The sections whose rows bring software to the inventory: its own, and the devices an asset sync reads it on.
INVENTORY_FEED_SECTIONS: tuple[str, ...] = ("assets", "software")
#: How long the run lock lives without a refresh: a run of a worker that died frees it after this (#4329).
LOCK_SECONDS = 300
#: How often a live run refreshes its lock (#4329), well inside :data:`LOCK_SECONDS`, so a run of any length keeps it.
LOCK_REFRESH_SECONDS = 60
#: How much of an outbound run's error ``last_result`` keeps (#5082): a module's validation refusal lists the
#: accepted values before the field it names, so the old 500-character cut hid the field.
OUTBOUND_ERROR_CAP = 4000
#: The error a run cut by a worker shutdown records (#4329): retried, never a failure of the sync itself.
INTERRUPTED_ERROR = "interrupted (worker shutdown), retried"
#: When a scheduled run that met a failure that passes by itself (:func:`is_transient`, #2629) is tried again, all
#: within the hour.
RETRY_DELAYS: tuple[timedelta, ...] = (timedelta(minutes=5), timedelta(minutes=15), timedelta(minutes=30))
#: #5131: a sync that met another writer of the organization's assets waits this long, queued, never failed.
BUSY_RETRY = timedelta(minutes=1)
#: Watchlist signals one recheck savepoint decides again; halved on a statement timeout (#2629).
RECHECK_SYNC_BATCH = 100
#: The smallest recheck batch before the recheck gives up for this run.
RECHECK_MIN_BATCH = 10
#: Recheck batches one run decides at most (the rest waits for the next run: the recheck is idempotent).
RECHECK_MAX_ROUNDS = 50
#: #6358: the wall seconds the signal side of one run spends at most; what is left stays owed to the next run.
RECHECK_WALL_SECONDS = 240.0
#: #6358: how long a repeating sync may go without a finished run before the scheduler runs it again.
OVERDUE_AFTER: dict[str, timedelta] = {
    "hourly": timedelta(hours=3),
    "daily": timedelta(hours=26),
    "weekly": timedelta(days=8),
}
#: #6358: an overdue sync is queued again at most this often.
OVERDUE_RETRY = timedelta(minutes=30)
#: #6358: the fields of a result that say how a run was retried or queued: never carried to a later run.
_RUN_STATE_FIELDS = ("retry_attempt", "retry_at", "queued_behind_writer")
#: The fields of a result that say which rechecks its run left owed: kept until a run completes them.
OWED_FIELDS = ("held_recheck_pending", "source_recheck_pending", "version_recheck_pending")
#: #6358: when the signal side of the current run must stop (``time.monotonic``), ``None`` outside one.
_RECHECK_DEADLINE: contextvars.ContextVar[float | None] = contextvars.ContextVar(
    "inventory_recheck_deadline", default=None
)


def _recheck_out_of_time() -> bool:
    """#6358: whether the signal side of the current run spent :data:`RECHECK_WALL_SECONDS`."""
    deadline = _RECHECK_DEADLINE.get()
    return deadline is not None and time.monotonic() >= deadline


class SyncRefusedError(ValueError):
    """A sync definition the API refuses (an unknown section, source or schedule)."""


#: The schedules of a sync (#5308): ``once`` runs at save and stays listed, the others repeat.
FREQUENCIES: tuple[str, ...] = ("once", "hourly", "daily", "weekly")
#: The one-off schedule (#5308): an import is a sync with this schedule, editable to a repeating one.
ONCE = "once"


#: Most source ids one sync may exclude.
MAX_EXCLUSIONS = 1000


def clean_exclusions(ids: list[str]) -> list[str]:
    """Source ids stripped, deduplicated in order, empty ones dropped, bounded (#1134)."""
    return [i for i in dict.fromkeys(str(v).strip()[:200] for v in ids) if i][:MAX_EXCLUSIONS]


def zone(name: str) -> ZoneInfo:
    """The time zone *name*, or UTC when it is unknown."""
    try:
        return ZoneInfo(name or "UTC")
    except (ZoneInfoNotFoundError, ValueError):
        return ZoneInfo("UTC")


def validate(
    *,
    section: str,
    source: str,
    frequency: str,
    hour: int,
    minute: int,
    weekday: int,
    timezone: str,
    direction: str = "inbound",
) -> None:
    """Refuse a definition the scheduler could not run; nothing returned when it is valid."""
    from app.services.inventory import outbound
    from app.services.inventory import platform_import as imp

    if section == outbound.FINDINGS_SECTION:
        # #5082: a module's findings push, outbound only, apart from its inventory push.
        if source not in outbound.FINDINGS_SOURCES or direction != outbound.OUTBOUND:
            raise SyncRefusedError(f"findings push to {source or 'no source'} must be outbound to a findings module")
    elif section != ALL_SECTIONS and section not in SYNCABLE_SECTIONS:
        raise SyncRefusedError(f"section must be one of {', '.join((*SYNCABLE_SECTIONS, ALL_SECTIONS))}")
    if section not in (ALL_SECTIONS, outbound.FINDINGS_SECTION) and source not in imp.SECTION_SOURCES[section]:
        raise SyncRefusedError(f"{source or 'no source'} cannot feed {section}")
    if direction not in outbound.SYNC_DIRECTIONS:
        raise SyncRefusedError("direction must be inbound or outbound")
    if direction == outbound.OUTBOUND and (
        section == ALL_SECTIONS or not outbound.supports(section, source, direction)
    ):
        reason = outbound.directions(section, source)[1] if section != ALL_SECTIONS else "Sync all has no direction."
        raise SyncRefusedError(f"{section} to {source or 'no source'} cannot be outbound: {reason}")
    if frequency not in FREQUENCIES:
        raise SyncRefusedError("frequency must be once, hourly, daily or weekly")
    if frequency == ONCE and section == ALL_SECTIONS:
        raise SyncRefusedError("Sync all repeats: once is a schedule of one section sync")
    if not (0 <= hour <= 23 and 0 <= minute <= 59 and 0 <= weekday <= 6):
        raise SyncRefusedError("hour 0-23, minute 0-59, weekday 0 (Monday) to 6 (Sunday)")
    try:
        ZoneInfo(timezone)
    except (ZoneInfoNotFoundError, ValueError):
        raise SyncRefusedError(f"unknown time zone {timezone!r}") from None


def define(
    sync: Any,
    *,
    owner_id: uuid.UUID,
    section: str,
    source: str = "",
    filters: dict[str, Any] | None = None,
    batch_type: str = "",
    remove_gone: bool = True,
    excluded_external_ids: list[str] | None = None,
    frequency: str = "daily",
    hour: int = 6,
    minute: int = 0,
    weekday: int = 0,
    timezone: str = "UTC",
    enabled: bool = True,
    direction: str | None = None,
) -> None:
    """Write a validated definition on *sync*, saved by *owner_id*; refused with :class:`SyncRefusedError`.

    Shared by the REST routes and the agent tools, so both save the same rows.
    Saving again is how a paused sync resumes: it then reads with this owner's token.
    *direction* omitted keeps the stored one (inbound for a new sync) and the rows an outbound run created.
    """
    stored_direction = getattr(sync, "direction", None) or "inbound"
    direction = direction or stored_direction
    all_sections = section == ALL_SECTIONS
    source = "" if all_sections else source
    validate(
        section=section,
        source=source,
        frequency=frequency,
        hour=hour,
        minute=minute,
        weekday=weekday,
        timezone=timezone,
        direction=direction,
    )
    if stored_direction != direction:
        # The rows created on the platform belong to the outbound run that made them: a new direction starts clean.
        sync.outbound_ids = {}
    elif getattr(sync, "outbound_ids", None) is None:
        sync.outbound_ids = {}
    sync.direction = direction
    sync.section = section
    sync.source = source
    sync.filters = {} if all_sections else dict(filters or {})
    sync.batch_type = "" if all_sections else (batch_type or "")[:64]
    sync.remove_gone = False if all_sections else bool(remove_gone)
    if excluded_external_ids is not None:
        sync.excluded_external_ids = [] if all_sections else clean_exclusions(excluded_external_ids)
    elif getattr(sync, "excluded_external_ids", None) is None:
        sync.excluded_external_ids = []
    sync.frequency = frequency
    sync.hour, sync.minute, sync.weekday = hour, minute, weekday
    sync.timezone = timezone
    sync.enabled = enabled
    sync.owner_user_id = owner_id
    sync.paused_reason = ""
    now = datetime.now(UTC)
    if not enabled:
        sync.next_run_at = None
    elif frequency == ONCE:
        # #5308: a one-off runs at save (a new import, or an edit of its filters); it is then listed with no next run.
        sync.next_run_at = now
    else:
        sync.next_run_at = next_run(sync, now)


def in_scope(section: str, scope: str) -> bool:
    """Whether a sync of *section* shows in *scope* (empty: every scope)."""
    return not scope or section == ALL_SECTIONS or section in SECTION_SCOPES.get(scope, ())


async def all_syncs(db: AsyncSession, scope: str = "") -> list[OrganizationContextSync]:
    """Every sync of *scope*, the global ``all`` schedule first, then in the order they were saved."""
    rows = (
        (await db.execute(select(OrganizationContextSync).order_by(OrganizationContextSync.created_at))).scalars().all()
    )
    return sorted((r for r in rows if in_scope(r.section, scope)), key=lambda r: r.section != ALL_SECTIONS)


async def inventory_fed(db: AsyncSession) -> bool:
    """Whether a running inbound sync fills the assets or the software of the inventory (#6843).

    An outbound sync writes to its platform, the ``all`` schedule only runs the others, and a sync
    switched off or paused fills nothing.
    """
    sync = OrganizationContextSync
    found = await db.execute(
        select(sync.id)
        .where(
            sync.section.in_(INVENTORY_FEED_SECTIONS),
            sync.direction == "inbound",
            sync.enabled.is_(True),
            sync.paused_reason == "",
        )
        .limit(1)
    )
    return found.first() is not None


async def global_sync_exists(db: AsyncSession) -> bool:
    """Whether the one ``all`` schedule is saved already."""
    found = await db.execute(select(OrganizationContextSync.id).where(OrganizationContextSync.section == ALL_SECTIONS))
    return found.first() is not None


def next_run(sync: Any, after: datetime) -> datetime | None:
    """The first run time of *sync* strictly after *after* (UTC), in the sync's time zone; ``None`` once (#5308)."""
    if sync.frequency == ONCE:
        return None
    tz = zone(sync.timezone)
    local = after.astimezone(tz)
    if sync.frequency == "hourly":
        candidate = local.replace(minute=sync.minute, second=0, microsecond=0)
        if candidate <= local:
            candidate += timedelta(hours=1)
        return candidate.astimezone(UTC)
    candidate = local.replace(hour=sync.hour, minute=sync.minute, second=0, microsecond=0)
    if sync.frequency == "weekly":
        candidate += timedelta(days=(sync.weekday - candidate.weekday()) % 7)
        if candidate <= local:
            candidate += timedelta(days=7)
    elif candidate <= local:
        candidate += timedelta(days=1)
    return candidate.astimezone(UTC)


def records_busy_error() -> type[Exception]:
    """The asset lock's busy error (#4190), imported late as the records module imports the store."""
    from app.services.inventory.asset_records import OrganizationAssetsBusyError

    return OrganizationAssetsBusyError


def _pausing(error: str | None) -> bool:
    """Whether *error* means the owner cannot read the platform any more: the sync pauses until a person acts."""
    return kind_of(error) is FailureKind.NO_CREDENTIAL


def is_transient(error: BaseException | str | None) -> bool:
    """Whether *error* passes by itself, so the run is retried soon instead of the next day (#2629).

    Read from the kind the failure carries or the exception's type, never from its words: a statement timeout, a
    provider's throttle, outage or timeout, a dropped connection.
    """
    return kind_of(error) in PASSING or (isinstance(error, BaseException) and is_interrupted(error))


def is_interrupted(error: BaseException | None) -> bool:
    """Whether *error* means the run was cut under it (#4329): a cancellation or a dead session.

    A worker shutdown cancels the in-flight run; the cancellation closes its database
    connection, so what the run meets next is ``asyncio.CancelledError``, a closed or
    invalidated connection (``InterfaceError``, ``ResourceClosedError``, ``connection_invalidated``)
    or SQLAlchemy's ``PendingRollbackError``. Read from the types along the exception chain, never
    from their words. A statement timeout is not one: the connection survives it and the recheck
    takes the batch again at half the size.
    """
    from sqlalchemy.exc import DBAPIError, InterfaceError, PendingRollbackError, ResourceClosedError

    seen: set[int] = set()
    current: BaseException | None = error
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, asyncio.CancelledError | PendingRollbackError | InterfaceError | ResourceClosedError):
            return True
        if isinstance(current, DBAPIError) and current.connection_invalidated:
            return True
        if type(current).__name__ in {"InterfaceError", "ConnectionDoesNotExistError"}:
            return True  # asyncpg's own, before SQLAlchemy wraps it
        current = current.__cause__ or current.__context__
    return False


def schedule_after(sync: Any, result: dict[str, Any] | None, *, prior_attempts: int, now: datetime) -> datetime | None:
    """The next run of *sync* after a run that answered *result*, a retry first when it failed transiently.

    A transient failure (:func:`is_transient`) retries after :data:`RETRY_DELAYS` (attempt
    *prior_attempts* + 1), never later than the next scheduled run; the attempt and the retry
    time are written on *result* so the sync row shows them. Any other outcome, or the retries
    spent, keeps the schedule. A one-off (#5308) has no next run: ``None``, its retries apart.
    """
    scheduled = next_run(sync, now)
    result = result if isinstance(result, dict) else None
    if result is None or not result.get("transient") or prior_attempts >= len(RETRY_DELAYS):
        return scheduled
    retry_at = now + RETRY_DELAYS[prior_attempts]
    if scheduled is not None:
        retry_at = min(retry_at, scheduled)
    result["retry_attempt"] = prior_attempts + 1
    result["retry_at"] = retry_at.isoformat()
    return retry_at


def _prior_attempts(sync: Any) -> int:
    """The retries already made since the last run that did not fail transiently."""
    last = getattr(sync, "last_result", None)
    if not isinstance(last, dict) or not last.get("transient") or last.get("interrupted"):
        # #6358: a run cut by a worker stop never spends the retry budget.
        return 0
    try:
        return max(0, int(last.get("retry_attempt") or 0))
    except (TypeError, ValueError):
        return 0


async def _owner(db: AsyncSession, sync: OrganizationContextSync) -> tuple[User | None, str]:
    """The user a run reads as, or the reason it cannot run.

    A sync of OpenCTI, OpenAEV or OpenCRQ reads as the user chosen to act in
    that module (#2650), who needs no administrator role; any other sync reads
    as the administrator who saved it. Never a fallback to another user.
    """
    from app.services.module_run_as import is_module

    module = is_module(getattr(sync, "source", ""))
    if sync.owner_user_id is None:
        if module:
            return None, "Choose who this sync runs as."
        return None, "The administrator who saved this sync no longer exists. Save it again."
    owner = await db.get(User, sync.owner_user_id)
    if owner is None or not owner.is_active:
        if module:
            return None, "The user this sync runs as is no longer active. Choose who this sync runs as."
        return None, "The administrator who saved this sync is no longer active. Save it again."
    if module:
        return owner, ""
    if not owner.is_admin:
        return None, "The administrator who saved this sync is no longer an administrator. Save it again."
    return owner, ""


async def _take_lock(sync_id: uuid.UUID) -> bool:
    """One run of a sync at a time, across workers; True when this run holds it."""
    from app.core.redis import redis_client

    try:
        redis = await redis_client()
        # #5131: the value is the run's start, read by the Sources page's "Running since".
        started = datetime.now(UTC).isoformat()
        return bool(await redis.set(f"copilot:org_context_sync:{sync_id}", started, nx=True, ex=LOCK_SECONDS))
    except Exception as exc:  # no Redis: the tick lock still serialises the scheduler
        logger.warning("Organization sync lock unavailable: %s", format_exception_message(exc))
        return True


async def _refresh_lock(sync_id: uuid.UUID) -> None:
    """Keep the run lock of *sync_id* alive while the run lives (#4329); cancelled when the run ends.

    A run may last longer than :data:`LOCK_SECONDS` (a large asset sync and its recheck): without a
    refresh a second run of the same sync could start while the first still writes. A refresh that
    fails is logged and tried again at the next beat.
    """
    from app.core.redis import redis_client

    while True:
        await asyncio.sleep(LOCK_REFRESH_SECONDS)
        try:
            redis = await redis_client()
            await redis.expire(f"copilot:org_context_sync:{sync_id}", LOCK_SECONDS)
        except Exception as exc:
            logger.warning("Organization sync lock refresh failed: %s", format_exception_message(exc))


async def _stop(task: asyncio.Task[None]) -> None:
    """Stop the lock refresh *task* and wait for it, so it never outlives the run."""
    task.cancel()
    # asyncio.wait never raises the task's own cancellation, and lets a cancellation of the run itself through.
    await asyncio.wait([task])


def _cancelling() -> bool:
    """Whether the current task was asked to stop (#4329): a swallowed cancellation still counts."""
    task = asyncio.current_task()
    return bool(task is not None and task.cancelling())


def _cut(exc: BaseException) -> bool:
    """Whether a recheck error must end the run instead of becoming a warning (#4329)."""
    return is_interrupted(exc) or _cancelling()


def _session_usable(db: Any) -> bool:
    """Whether *db* can still write (#4329): False once a failed flush or a cut connection left it to roll back."""
    try:
        return bool(getattr(db, "is_active", True))
    except Exception:
        return False


async def lock_seconds_left(sync_id: uuid.UUID) -> int | None:
    """Seconds left on the run lock of *sync_id* (#4190): ``None`` when no run of it holds the lock."""
    from app.core.redis import redis_client

    try:
        redis = await redis_client()
        ttl = await redis.ttl(f"copilot:org_context_sync:{sync_id}")
    except Exception as exc:  # no Redis: nothing says a run is in progress
        logger.warning("Organization sync lock unreadable: %s", format_exception_message(exc))
        return None
    if ttl is None or int(ttl) == -2:
        return None
    return max(0, int(ttl)) if int(ttl) >= 0 else LOCK_SECONDS


async def running_since(sync_id: uuid.UUID) -> str | None:
    """When the run holding the lock of *sync_id* started (#5131): ``None`` when no run holds it.

    ``""`` when a run holds it but its start is unknown (a lock taken by an older build). Never raises.
    """
    from app.core.redis import redis_client

    try:
        redis = await redis_client()
        value = await redis.get(f"copilot:org_context_sync:{sync_id}")
    except Exception as exc:  # no Redis: nothing says a run is in progress
        logger.warning("Organization sync lock unreadable: %s", format_exception_message(exc))
        return None
    if value is None:
        return None
    text = value.decode() if isinstance(value, bytes) else str(value)
    try:
        return datetime.fromisoformat(text).isoformat()
    except ValueError:
        return ""


def is_queued(sync: Any, *, running: bool, now: datetime | None = None) -> bool:
    """Whether *sync* waits for the scheduler (#5131): enabled, unpaused, not running, and due now or waiting
    behind another writer of the organization's assets."""
    due = getattr(sync, "next_run_at", None)
    if (
        running
        or due is None
        or not bool(getattr(sync, "enabled", False))
        or str(getattr(sync, "paused_reason", "") or "")
    ):
        return False
    last = getattr(sync, "last_result", None)
    if isinstance(last, dict) and last.get("queued_behind_writer"):
        return True
    return bool(due <= (now or datetime.now(UTC)))


async def assets_busy(db: AsyncSession) -> bool:
    """Whether another writer holds the primary organization's asset lock now (#4190); never waits.

    The try takes the lock for the transaction of *db* when it is free: the caller commits or
    rolls back at once, which releases it.
    """
    from app.services.inventory import asset_records as records
    from app.services.organization.profile import current_version

    version = await current_version(db)
    if version is None or version.organization_id is None:
        return False
    return not await records.try_lock_organization(db, version.organization_id)


def queue_now(sync: Any, now: datetime | None = None) -> datetime:
    """Queue *sync* for the scheduler's next tick (#4190): its ``next_run_at`` becomes now.

    The run itself is the scheduled one (:func:`run_due_syncs`): its outcome lands on
    ``last_run_at`` / ``last_result``, then the schedule takes over again. The caller commits.
    """
    when = now or datetime.now(UTC)
    sync.next_run_at = when
    return when


async def _release_lock(sync_id: uuid.UUID) -> None:
    from app.core.redis import redis_client

    try:
        redis = await redis_client()
        await redis.delete(f"copilot:org_context_sync:{sync_id}")
    except Exception as exc:
        logger.warning("Organization sync lock release failed: %s", format_exception_message(exc))


def sync_provenance(plan: Any, sync: OrganizationContextSync, owner: User) -> dict[str, dict[str, str]]:
    """The import's provenance, naming the sync that wrote it and who saved it."""
    from app.services.inventory import platform_import as imp

    sources = imp.provenance(plan, sync.filters or {})
    for entry in sources.values():
        entry["basis"] = f"scheduled sync {sync.id} saved by {owner.email}; {entry['basis']}"[:500]
    return sources


def _links_changed(links: Any) -> bool:
    """Whether a primary-asset link sync summary wrote anything (#1591 S3)."""
    return isinstance(links, dict) and any(int(links.get(k) or 0) for k in ("added", "updated", "removed"))


def recheck_warning(rechecked: Any) -> str | None:
    """#2781: the run's warning when the held-signal recheck failed, else ``None``.

    The sync itself landed, so its ``error`` stays empty; a failed post-step is a
    warning on the run (the Syncs page shows it), never a plain green.
    """
    error = rechecked.get("error") if isinstance(rechecked, dict) else None
    return f"Held signals not decided again: {error}"[:500] if error else None


@dataclass
class _Part:
    """#6607: what one part of a signal side did in this run, kept when it is taken again on unused time."""

    since: datetime | None = None
    counts: dict[str, Any] = field(default_factory=dict)
    rounds: int = 0
    batch: int = field(default_factory=lambda: RECHECK_SYNC_BATCH)
    #: The held signals confirmed so far, under the opening cap (#6360).
    opened: int = 0
    #: The version recheck's matcher: its index and its read position.
    matcher: Any = None
    #: Whether the part stopped on its share of the wall budget with rounds left.
    out_of_time: bool = False

    def begin(self) -> datetime:
        """Start the part, or go on with it: when this run first took it."""
        self.since = self.since or datetime.now(UTC)
        for key in ("truncated", "remaining"):
            self.counts.pop(key, None)
        return self.since


_PartWork = Callable[[_Part], Awaitable[dict[str, Any]]]


async def _share_budget(due: list[tuple[str, _PartWork]]) -> dict[str, dict[str, Any]]:
    """#6607: run every part due under the wall budget, each with an equal share of what is left when it starts.

    The time a part leaves unused goes to the parts after it, then to the parts their share cut, taken again
    from where they stopped until the budget is spent: a large backlog never takes the time of the others.
    """
    end = _RECHECK_DEADLINE.get()
    runs = {name: _Part() for name, _work in due}
    done: dict[str, dict[str, Any]] = {}
    while due:
        for index, (name, work) in enumerate(due):
            runs[name].out_of_time = False
            if end is None:
                done[name] = await work(runs[name])
                continue
            now = time.monotonic()
            token = _RECHECK_DEADLINE.set(now + max(0.0, end - now) / (len(due) - index))
            try:
                done[name] = await work(runs[name])
            finally:
                _RECHECK_DEADLINE.reset(token)
        if end is None or time.monotonic() >= end:
            break
        due = [(name, work) for name, work in due if runs[name].out_of_time]
    return done


@dataclass
class VersionSweep:
    """#6607: where a version recheck stands (:func:`_recheck_version_unverified`), kept as ``version_recheck_pending``.

    The candidates that name no product of the read keep their place, so a recheck that started again from the
    oldest at each run would spend its share on them and never reach the later ones: it goes on after the last
    one read. A read that writes software meanwhile never moves it back either (an hourly read would restart it
    for ever): it is taken from the position on, then :meth:`restart` goes over the oldest once more for it.
    Never a list of products: they are read from the inventory.
    """

    #: The signals decided before this are to decide; ``None``: before the next run that takes the recheck.
    since: datetime | None = None
    #: The last candidate read (``updated_at``, id).
    after: tuple[datetime, uuid.UUID] | None = None
    #: When software was written while the recheck was owed (``True``: by the run about to take it).
    again: datetime | bool = False

    @classmethod
    def due(cls, previous: dict[str, Any], *, read: bool) -> VersionSweep | None:
        """The recheck a run has to take: the one *previous* left owed, a new one when it *read* software, or none."""
        sweep = cls.owed(previous.get("version_recheck_pending"))
        if sweep is None or sweep.after is None:
            return cls() if sweep is not None or read else None
        if read:
            sweep.again = True
        return sweep

    @classmethod
    def owed(cls, value: Any) -> VersionSweep | None:
        """The recheck written as *value*; one that cannot be read starts from the oldest."""
        if not value:
            return None
        try:
            since, after, again = value["since"], value["after"], value["again"]
            return cls(
                since=datetime.fromisoformat(since) if since else None,
                after=(datetime.fromisoformat(after[0]), uuid.UUID(after[1])) if after else None,
                again=datetime.fromisoformat(again) if isinstance(again, str) else bool(again),
            )
        except (AttributeError, IndexError, KeyError, TypeError, ValueError):
            return cls()

    def as_json(self) -> dict[str, Any]:
        return {
            "since": self.since.isoformat() if self.since else None,
            "after": [self.after[0].isoformat(), str(self.after[1])] if self.after else None,
            "again": self.again.isoformat() if isinstance(self.again, datetime) else self.again,
        }

    def begin(self, now: datetime) -> None:
        """The inventory the run wrote is committed: what was waiting for this run is dated *now*."""
        self.since = self.since or now
        if self.again is True:
            self.again = now

    def restart(self) -> bool:
        """The candidates ran out: whether software written meanwhile sends the recheck back to the oldest."""
        if not isinstance(self.again, datetime):
            return False
        self.since, self.after, self.again = self.again, None, False
        return True


async def _recheck_held_signals(db: AsyncSession, part: _Part | None = None) -> dict[str, Any]:
    """#1591 S3: decide again the watchlist signals held for scope; never fails the sync.

    #2629: in batches of :data:`RECHECK_SYNC_BATCH`, each in its own savepoint, so one
    statement fits the database's statement timeout; a batch that times out is rolled back
    alone and taken again at half the size, down to :data:`RECHECK_MIN_BATCH`. The recheck is
    idempotent (a decided signal moves past *since*), so what one run leaves the next one takes.

    #4206: a run that stops on :data:`RECHECK_MAX_ROUNDS` with signals left answers
    ``truncated: true`` and ``remaining`` (one count with the same filter); :func:`run_sync`
    then leaves ``held_recheck_pending`` so the next run keeps draining.

    #6360: at most :func:`ctem_scope_gate_store.held_open_cap` signals are confirmed (or joined to a case)
    per run; a run that reaches it answers ``open_cap`` and, with signals left, ``truncated`` and
    ``remaining``, so the recheck stays owed and the next sync goes on. Never a wave of cases from one sync.

    #2781: the OpenCTI reads of a batch are taken before its savepoint opens
    (:func:`ctem_scope_gate_store.prefetch_held`), never inside it: they release the
    connection with a commit, which would close the transaction the savepoint runs in.
    """
    from app.core.utils import is_statement_timeout
    from app.services.ctem.scoping import scope_gate_store as ctem_scope_gate_store
    from app.services.organizations import get_primary

    part = part or _Part()
    try:
        primary = await get_primary(db)
        if primary is None:
            return {}
        await db.flush()
    except Exception as exc:
        if _cut(exc):
            raise  # #4329: the run was cut under it, never a recheck warning on a dead session
        logger.warning("CTEM held signals not decided again after the sync", exc_info=True)
        return {**part.counts, "error": format_exception_message(exc)[:300]}
    # #6360: the confirmations one sync's held recheck makes at most; the rest stay held and owed.
    cap = ctem_scope_gate_store.held_open_cap()
    since = part.begin()
    counts = part.counts
    ended_short = False
    while part.rounds < RECHECK_MAX_ROUNDS:
        if _recheck_out_of_time():
            part.out_of_time = True
            break  # #6358: the rest is owed to the next run (truncated below)
        part.rounds += 1
        batch = part.batch
        budget = cap - part.opened if cap > 0 else None
        try:
            await ctem_scope_gate_store.prefetch_held(db, organization_id=primary.id, since=since, batch=batch)
            async with db.begin_nested():
                decided = await ctem_scope_gate_store.recheck_held(
                    db, organization_id=primary.id, since=since, batch=batch, prefetched=True, open_budget=budget
                )
        except Exception as exc:
            if _cut(exc):
                raise  # #4329
            if is_statement_timeout(exc) and batch > RECHECK_MIN_BATCH:
                part.batch = max(RECHECK_MIN_BATCH, batch // 2)
                logger.info("CTEM held signals: statement timeout, batch now %d", part.batch)
                continue
            logger.warning("CTEM held signals not decided again after the sync", exc_info=True)
            return {**counts, "error": format_exception_message(exc)[:300]}
        capped = int(decided.pop("capped", 0) or 0)
        for state, count in decided.items():
            counts[state] = counts.get(state, 0) + count
        part.opened += ctem_scope_gate_store.openings(decided)
        if capped or (cap > 0 and part.opened >= cap):
            # #6360: the opening cap is reached: the signals left stay held, the recheck stays owed.
            counts["open_cap"] = cap
            break
        if sum(decided.values()) < batch:
            ended_short = True
            break
    if not ended_short:
        # #4206: the round cap is not completion: say the backlog was cut and how much is left.
        # #6360: so is the opening cap: the next sync goes on from the signals left held.
        await _mark_truncated(
            db, counts, lambda: ctem_scope_gate_store.count_held(db, organization_id=primary.id, since=since)
        )
    return counts


async def _mark_truncated(db: AsyncSession, counts: dict[str, Any], count: Callable[[], Awaitable[int]]) -> None:
    """#4206: a recheck that hit :data:`RECHECK_MAX_ROUNDS` says so, with what is left when one count can read it.

    The count runs in a savepoint of its own: a failure (a statement timeout) leaves the caller's
    transaction usable and the result without ``remaining``, still ``truncated``.
    """
    try:
        async with db.begin_nested():
            remaining = await count()
    except Exception as exc:
        if _cut(exc):
            raise  # #4329
        logger.info("CTEM recheck: the signals left after the round cap were not counted", exc_info=True)
        counts["truncated"] = True
        return
    if remaining > 0:  # the last full batch was exactly the backlog: nothing left, nothing to say
        counts["truncated"] = True
        counts["remaining"] = remaining


def recheck_truncated(rechecked: Any) -> bool:
    """#4206: whether a recheck result (held or source) stopped on the round cap with signals left."""
    return isinstance(rechecked, dict) and bool(rechecked.get("truncated"))


def record_source_recheck(result: dict[str, Any], unmatched: dict[str, Any]) -> None:
    """#3509, #4206: the source recheck of an assets run written on its *result*.

    A failed recheck (#3509) or one cut by the round cap (#4206) leaves ``source_recheck_pending``,
    so every following run keeps draining until one ends short; a complete one leaves nothing owed.

    #5083: the counts stay on the signal side (``ctem_source_rechecked``); the inventory's own fields
    (``warning``, ``recheck_truncated``) are never written by a recheck.
    """
    if unmatched:
        result["ctem_source_rechecked"] = unmatched
    if unmatched.get("error") or recheck_truncated(unmatched):
        result["source_recheck_pending"] = True


def _gained(result: dict[str, Any]) -> bool:
    """#5083: whether a run's inventory gained an asset (an added row written), the only change a waiting
    "not in your inventory" signal can newly match."""
    return bool(result.get("rows_written") and result.get("added"))


def source_recheck_due(result: dict[str, Any], previous: dict[str, Any]) -> bool:
    """#3509: whether an inbound assets run decides its source's unmatched signals again.

    #5083: when this run's inventory gained an asset, or the previous run of the same sync did: a signal
    the live listener decided while that previous run was between its writes and its commit (it read the
    inventory before them) is taken by this run. A run that only updated assets (every GitHub run moves
    ``last_seen``) never re-decides the backlog: nothing new could match it. A run that owed the recheck
    and did not complete it (a provider error, a failed recheck, a round cap, an exception) leaves
    ``source_recheck_pending`` on its result, so the obligation survives until a run decides the backlog.
    """
    return bool(_gained(result) or _gained(previous) or previous.get("source_recheck_pending"))


#: #5083: the tracked pass of the signal side of an inventory run (``get_ctem_pass_outcomes``).
SIGNAL_RECHECK_NAME = "inventory_signal_recheck"


def _left_out_due(sync: OrganizationContextSync, plan: Any) -> bool:
    """#5083: an assets read that left repositories out: their waiting signals are discarded."""
    return _records_left_out(sync, plan) and bool(getattr(plan, "left_out", None))


def _records_left_out(sync: OrganizationContextSync, plan: Any) -> bool:
    """#6760: whether the repositories this read left out are kept for the CTEM gate, as the source declares."""
    from app.services.inventory.connectors import code

    return not plan.error and sync.section == "assets" and sync.source in code.LEFT_OUT_DISCARDS_SIGNALS


async def _discard_left_out(db: AsyncSession, source: str, left_out: dict[str, str]) -> dict[str, Any]:
    """#5083: the waiting signals of the repositories the read of *source* left out, discarded in a savepoint."""
    from app.services.ctem.scoping import scope_gate_store as ctem_scope_gate_store
    from app.services.organizations import get_primary

    try:
        async with db.begin_nested():
            primary = await get_primary(db)
            if primary is None:
                return {}
            count = await ctem_scope_gate_store.discard_left_out_repositories(
                db, organization_id=primary.id, source=source, left_out=left_out
            )
    except Exception as exc:
        if _cut(exc):
            raise  # #4329
        logger.warning("CTEM signals of left-out repositories not discarded after the sync", exc_info=True)
        return {"error": format_exception_message(exc)[:300]}
    return {"discarded": count}


async def _signal_recheck(
    db: AsyncSession,
    sync: OrganizationContextSync,
    plan: Any,
    result: dict[str, Any],
    previous: dict[str, Any],
    *,
    held: bool,
    source: bool,
    versions: list[str] | None = None,
    written: list[str] | None = None,
    sweep: VersionSweep | None = None,
) -> None:
    """#5083: the signal side of an inventory run, on its own tracked pass (:data:`SIGNAL_RECHECK_NAME`).

    #5700: *versions*, the products an endpoint read reported with a running version: the signals of any
    source parked ``version_not_verified`` on one of them are decided again (:func:`_recheck_version_unverified`).
    #6335: *written*, every product that read wrote: the ``subject_unresolved`` signals of any source naming
    one of them are decided again in the same pass (the sync's own source left out when *source* took it).
    #6607: *sweep*, where the version recheck starts or goes on; each part due has its share of the wall budget
    (:func:`_share_budget`), so a large backlog of one never leaves another without time.

    Its outcome goes to ``result["signal_recheck"]`` and to the pass outcomes, never to the inventory's
    ``warning`` or counters: a recheck backlog or failure never turns an inventory sync orange. What it
    could not finish stays owed (``held_recheck_pending``, ``source_recheck_pending``,
    ``version_recheck_pending``) for the next run, and the pass reads ``partial`` (``stopped``) when a part
    was cut or failed.
    """
    from app.services.ctem.scheduling import pass_runs as ctem_pass_runs

    owed = bool(previous.get("version_recheck_pending"))
    if sweep is None and (versions or written):
        sweep = VersionSweep()
    own_source = str(sync.source or "")

    async def _source(part: _Part) -> dict[str, Any]:
        # #3509: the unmatched signals this source recorded before its assets reached the inventory.
        return await _recheck_source_unmatched(db, own_source, part=part)

    async def _versions(part: _Part) -> dict[str, Any]:
        # #5700: a running version an endpoint read wrote can prove a CVE signal of any source parked for want of it.
        # #6335: a product it wrote can resolve the subject of a signal of any source parked subject_unresolved.
        return await _recheck_version_unverified(
            db,
            list(versions or ()),
            written=list(written or ()),
            exclude_source=own_source if source else None,
            sweep=sweep,
            stored=own_source if owed else None,
            part=part,
        )

    async def _held(part: _Part) -> dict[str, Any]:
        # #1591 S3: a link or a device's software changed: the watchlist signals held for scope are decided again.
        return await _recheck_held_signals(db, part=part)

    async def _work() -> dict[str, Any]:
        outcome: dict[str, Any] = {"sync": f"{sync.section} from {sync.source}"}
        if _left_out_due(sync, plan):
            discarded = await _discard_left_out(db, sync.source, dict(getattr(plan, "left_out", None) or {}))
            if discarded.get("discarded"):
                outcome["left_out_discarded"] = discarded["discarded"]
            if discarded.get("error"):
                outcome["left_out_error"] = discarded["error"]
        due: list[tuple[str, _PartWork]] = []
        if source:
            due.append(("source", _source))
        if sweep is not None:
            due.append(("versions", _versions))
        if held:
            due.append(("held", _held))
        done = await _share_budget(due)
        outcome.update(done)
        left = {name for name, part in done.items() if part.get("error") or recheck_truncated(part)}
        if "held" in left:
            result["held_recheck_pending"] = True
        if "source" in left:
            result["source_recheck_pending"] = True
        if "versions" in left and sweep is not None:
            result["version_recheck_pending"] = sweep.as_json()
        remaining = sum(int(part.get("remaining") or 0) for part in done.values())
        if remaining:
            outcome["remaining"] = remaining
        errors = [str(part["error"]) for part in done.values() if part.get("error")]
        if outcome.get("left_out_error"):
            errors.append(str(outcome["left_out_error"]))
        if errors:
            outcome["error"] = "; ".join(errors)[:500]
        if left or errors:
            outcome["stopped"] = True  # read ``partial``, never ``completed`` (#6607)
        return outcome

    settings = {
        "batch": RECHECK_SYNC_BATCH,
        "max_rounds": RECHECK_MAX_ROUNDS,
        "held": held,
        "source": source,
        "versions": len(versions or ()),
        "written": len(written or ()),
        "versions_owed": owed,
    }
    # #6358: one wall budget for the whole signal side, read by every recheck loop.
    token = _RECHECK_DEADLINE.set(time.monotonic() + RECHECK_WALL_SECONDS)
    try:
        result["signal_recheck"] = await ctem_pass_runs.track(SIGNAL_RECHECK_NAME, settings, _work())
    finally:
        _RECHECK_DEADLINE.reset(token)


async def _checkpoint(
    db: AsyncSession,
    sync: OrganizationContextSync,
    result: dict[str, Any],
    *,
    held: bool,
    source: bool,
    versions: VersionSweep | None = None,
) -> None:
    """#6358: commit the inventory a run wrote before its signal side.

    The asset writes hold the organization's advisory lock for their transaction: committed here, the
    lock is free for every other writer while the recheck runs (it was held for hours, and every other
    sync failed busy behind it), and a worker stop during the recheck no longer rolls the inventory
    back. The row records the run as finished with its recheck owed, so a cut recheck is taken by the
    next run (``held_recheck_pending``, ``source_recheck_pending``, #6607 ``version_recheck_pending``).
    """
    if not _session_usable(db):
        return
    at = datetime.now(UTC)
    staged = {k: v for k, v in result.items() if k not in _RUN_STATE_FIELDS}
    staged["inventory_committed_at"] = at.isoformat()
    staged["ended_at"] = at.isoformat()
    staged["recheck_owed"] = {"held": held, "source": source, "versions": versions is not None}
    if held:
        staged["held_recheck_pending"] = True
    if source:
        staged["source_recheck_pending"] = True
    if versions is not None:
        staged["version_recheck_pending"] = versions.as_json()
    sync.last_run_at = at
    sync.last_result = staged
    await db.commit()
    result["inventory_committed_at"] = staged["inventory_committed_at"]
    result["recheck_owed"] = dict(staged["recheck_owed"])


def version_recheck_products(plan: Any, result: dict[str, Any]) -> list[str]:
    """#5700: the products an endpoint read wrote with a running version, ``[]`` when it wrote none (pure).

    #6609: and the OS family of the devices whose ``os_version`` it changed, with no software change at all: a Mac
    that updates is no longer below the fix of a parked macOS CVE.
    """
    from app.services.ctem.scoping.scope_gate_store import versioned_products

    if getattr(plan, "error", None):
        return []
    products = versioned_products(getattr(plan, "software", None)) if result.get("software_changed") else []
    return list(dict.fromkeys([*products, *sorted(getattr(plan, "os_changed", None) or ())]))


def written_recheck_products(plan: Any, result: dict[str, Any]) -> list[str]:
    """#6335: every product an endpoint read wrote, ``[]`` when it wrote none (pure)."""
    from app.services.ctem.scoping.scope_gate_store import written_products

    if getattr(plan, "error", None) or not result.get("software_changed"):
        return []
    return written_products(getattr(plan, "software", None))


def keep_source_recheck_owed(section: str | None, result: dict[str, Any], previous: dict[str, Any]) -> None:
    """#3509: mark *result* as still owing the source recheck when this run could not complete it.

    #4206: a held-signal recheck the previous run left on the round cap stays owed as well, and #6607 a version
    recheck, at the position it reached.
    """
    if section == "assets" and source_recheck_due(result, previous):
        result["source_recheck_pending"] = True
    if previous.get("held_recheck_pending"):
        result["held_recheck_pending"] = True
    if previous.get("version_recheck_pending"):
        result["version_recheck_pending"] = previous["version_recheck_pending"]


async def _recheck_source_unmatched(db: AsyncSession, source: str, part: _Part | None = None) -> dict[str, Any]:
    """#3509: decide again the unmatched signals of *source* after its asset sync wrote; never fails the sync.

    In batches of :data:`RECHECK_SYNC_BATCH`, each in its own savepoint (select, reads and decisions),
    so a statement timeout or a database error rolls back the batch alone and never the asset rows
    the sync wrote in the same transaction; a timed-out batch is taken again at half the size, down
    to :data:`RECHECK_MIN_BATCH`. At most :data:`RECHECK_MAX_ROUNDS` per run (the recheck is
    idempotent: the rest waits for the next run; #4206: such a run answers ``truncated: true`` and
    ``remaining``, and :func:`run_sync` leaves ``source_recheck_pending`` so the next run is owed).
    The primary organization is read in a savepoint of its own too, so a failed lookup leaves the
    caller's transaction usable. The sync's pending writes are flushed first, outside any savepoint:
    a failure there is the asset import's own and fails the sync, never a recheck warning.
    """
    from app.core.utils import is_statement_timeout
    from app.services.ctem.scoping import scope_gate_store as ctem_scope_gate_store
    from app.services.organizations import get_primary

    if not source:
        return {}
    part = part or _Part()
    await db.flush()
    try:
        async with db.begin_nested():
            primary = await get_primary(db)
    except Exception as exc:
        if _cut(exc):
            raise  # #4329
        logger.warning("CTEM unmatched signals of %s not decided again after the sync", source, exc_info=True)
        return {**part.counts, "error": format_exception_message(exc)[:300]}
    if primary is None:
        return {}
    since = part.begin()
    counts = part.counts
    ended_short = False
    while part.rounds < RECHECK_MAX_ROUNDS:
        if _recheck_out_of_time():
            part.out_of_time = True
            break  # #6358: the rest is owed to the next run (truncated below)
        part.rounds += 1
        batch = part.batch
        try:
            async with db.begin_nested():
                decided = await ctem_scope_gate_store.recheck_source_unmatched(
                    db, organization_id=primary.id, source=source, since=since, batch=batch
                )
        except Exception as exc:
            if _cut(exc):
                # #4329: a cancellation (a worker shutdown) closed the connection inside the savepoint: the run
                # ends here and is retried, never carried on to its audit and commit on a dead session.
                raise
            if is_statement_timeout(exc) and batch > RECHECK_MIN_BATCH:
                part.batch = max(RECHECK_MIN_BATCH, batch // 2)
                logger.info("CTEM unmatched signals of %s: statement timeout, batch now %d", source, part.batch)
                continue
            logger.warning("CTEM unmatched signals of %s not decided again after the sync", source, exc_info=True)
            return {**counts, "error": format_exception_message(exc)[:300]}
        for state, count in decided.items():
            counts[state] = counts.get(state, 0) + count
        if sum(decided.values()) < batch:
            ended_short = True
            break
    if not ended_short:
        # #4206: the round cap is not completion: the run says so and run_sync keeps the recheck owed.
        await _mark_truncated(
            db,
            counts,
            lambda: ctem_scope_gate_store.count_source_unmatched(
                db, organization_id=primary.id, source=source, since=since
            ),
        )
    return counts


async def _recheck_version_unverified(
    db: AsyncSession,
    products: list[str],
    *,
    written: list[str] | None = None,
    exclude_source: str | None = None,
    sweep: VersionSweep | None = None,
    stored: str | None = None,
    part: _Part | None = None,
) -> dict[str, Any]:
    """#5700: decide again the ``version_not_verified`` signals naming *products*; never fails the sync.

    The batches of :func:`_recheck_source_unmatched`: each in its own savepoint, halved on a statement
    timeout down to :data:`RECHECK_MIN_BATCH`, at most :data:`RECHECK_MAX_ROUNDS` per run (idempotent: a
    signal decided again moves past *since*).
    #6118: one :class:`VersionRecheckMatcher` for the run: the product index is built once, each reference
    matched once, and a round reads on after the candidates the round before it read; a round cut by
    the match budget or the scan cap (``matcher.unfinished``) is followed by another, never read as the end.
    #6335: *written* widens the same matcher to the ``subject_unresolved`` signals of any source (but
    *exclude_source*) naming a product the read wrote; same scan, budget, lane and savepoints.
    #6607: any stop before the candidates ran out (the wall budget, the round cap) answers ``truncated``, and
    *sweep* holds where the next run goes on. *stored*: the source whose products in the stored inventory are
    matched too, when an earlier run left the recheck owed.
    """
    from app.core.utils import is_statement_timeout
    from app.services.ctem.scoping import scope_gate_store as ctem_scope_gate_store
    from app.services.organizations import get_primary

    if not products and not written and not stored:
        return {}
    part = part or _Part()
    sweep = sweep or VersionSweep()
    await db.flush()
    try:
        async with db.begin_nested():
            primary = await get_primary(db)
            if primary is not None and stored and part.matcher is None:
                running, every = await ctem_scope_gate_store.stored_products(
                    db, organization_id=primary.id, source=stored
                )
                products = list(dict.fromkeys([*products, *running]))
                written = list(dict.fromkeys([*(written or ()), *every]))
    except Exception as exc:
        if _cut(exc):
            raise  # #4329
        logger.warning("CTEM version_not_verified signals not decided again after the sync", exc_info=True)
        return {**part.counts, "error": format_exception_message(exc)[:300]}
    if primary is None:
        return {}
    until = part.begin()
    sweep.begin(until)
    counts = part.counts
    if part.matcher is None:
        if not products and not written:
            return {}  # the source reports no product any more: nothing to match
        part.matcher = ctem_scope_gate_store.VersionRecheckMatcher(products, written, exclude_source)
        part.matcher.after = sweep.after
    matcher = part.matcher
    ended = False
    while part.rounds < RECHECK_MAX_ROUNDS:
        if _recheck_out_of_time():
            part.out_of_time = True  # #6358: the wall budget is spent
            break
        part.rounds += 1
        since = sweep.since or until
        try:
            async with db.begin_nested():
                decided = await ctem_scope_gate_store.recheck_version_unverified(
                    db,
                    organization_id=primary.id,
                    products=matcher.products,
                    since=since,
                    until=until if since < until else None,
                    batch=part.batch,
                    matcher=matcher,
                )
        except Exception as exc:
            if _cut(exc):
                raise  # #4329
            if is_statement_timeout(exc) and part.batch > RECHECK_MIN_BATCH:
                part.batch = max(RECHECK_MIN_BATCH, part.batch // 2)
                continue
            logger.warning("CTEM version_not_verified signals not decided again after the sync", exc_info=True)
            return {**counts, "error": format_exception_message(exc)[:300]}
        for state, count in decided.items():
            counts[state] = counts.get(state, 0) + count
        sweep.after = matcher.after
        # #6118: a round the match budget or the scan cap cut before the candidates ran out is no end.
        if matcher.exhausted or (sum(decided.values()) < part.batch and not matcher.unfinished):
            if not sweep.restart():
                ended = True
                break
            matcher.after = None
    if not ended:
        counts["truncated"] = True
    return counts


async def run_sync(db: AsyncSession, sync: OrganizationContextSync, *, trigger: str) -> dict[str, Any]:
    """Run one section sync now and record its result on the row (the caller commits).

    Answers ``{added, updated, removed, version, error, skipped}``; a run that
    finds another run of the same sync in progress is ``skipped`` and writes
    nothing.
    """
    from app.services.inventory import platform_import as imp
    from app.services.organization import profile as org_context

    result: dict[str, Any] = {"added": 0, "updated": 0, "removed": 0, "version": None, "error": None}
    previous = sync.last_result if isinstance(sync.last_result, dict) else {}
    # #4329: the id is read once, before the work: the finally never loads an attribute of a row
    # a failed flush or a cut connection expired.
    sync_id = sync.id
    if not await _take_lock(sync_id):
        return {**result, "skipped": "another run of this sync is in progress"}
    result["started_at"] = datetime.now(UTC).isoformat()
    heartbeat = asyncio.create_task(_refresh_lock(sync_id))
    try:
        owner, reason = await _owner(db, sync)
        if owner is None:
            sync.paused_reason = reason
            result["error"] = reason
            keep_source_recheck_owed(sync.section, result, previous)
            return result
        if (getattr(sync, "direction", None) or "inbound") == "outbound":
            await _run_outbound(db, sync, owner, result, trigger=trigger)
            return result
        # #6358: where a run spends its time, on its result: the read, the writes, the signal side.
        phases: dict[str, float] = {}
        result["phases"] = phases
        read_from = time.monotonic()
        plan, _version = await imp.preview_import(
            db,
            user_id=owner.id,
            section=sync.section,
            source=sync.source,
            filters=sync.filters or {},
            batch_type=sync.batch_type,
            remove_gone=sync.remove_gone,
            excluded_ids=list(getattr(sync, "excluded_external_ids", None) or []),
            sync_id=str(sync.id),
        )
        phases["read_seconds"] = round(time.monotonic() - read_from, 1)
        written_from = time.monotonic()
        result["added"], result["updated"] = len(plan.new), len(plan.updated)
        # Superseded rows (#1591: an older build's supporting-asset primary assets) count as removed, so a run
        # that only drops them still saves the cleaned profile.
        result["removed"] = (
            (len(plan.gone) - len(plan.gone_kept) if plan.remove_gone else 0)
            + len(plan.excluded_removed)
            + len(plan.superseded)
        )
        result["excluded"] = len(plan.excluded)
        if plan.error:
            result["error"] = plan.error[:500]
            if _pausing(plan.error):
                sync.paused_reason = plan.error[:500]
        elif plan.on_records:
            # Assets and asset groups (#1543): row writes by (source, external_id), no profile version.
            if plan.has_writes:
                result["rows_written"] = await imp.apply_record_import(
                    db, plan, actor=f"sync:{sync.id}:{owner.id}"[:120]
                )
                if plan.newly_missing:
                    # #6723: the records kept and newly marked as no longer returned, said on the run: a filter change
                    # or a lost permission shows here as a sudden number.
                    result["missing"] = plan.newly_missing
                if plan.still_unseen:
                    # #7459: listed by the source, removed here as unseen, not seen since.
                    result["still_unseen"] = len(plan.still_unseen)
        elif (plan.new or plan.updated or result["removed"]) and plan.profile is not None:
            saved = await org_context.save_version(
                db, plan.profile, source="import", author_user_id=owner.id, sources=sync_provenance(plan, sync, owner)
            )
            result["version"] = saved.version
        from app.services.inventory.connectors import opencrq_links
        from app.services.inventory.source_catalog import takes_filter

        if (
            not plan.error
            and takes_filter(sync.source, sync.section, opencrq_links.LINK_OPTION)
            and plan.profile is not None
        ):
            # Supporting asset -> primary asset links (#1591), on unless the sync's filter says "false".
            links = await opencrq_links.sync_links_for(
                db, user_id=owner.id, filters=sync.filters or {}, pa_rows=list(plan.profile.primary_assets)
            )
            if links is not None:
                result["links"] = links
        if not plan.error and plan.software:
            # An endpoint source (#1251): the software follows its devices even when no device row changed.
            # #5219: never its findings: each findings source has its own reader and schedule.
            result["software_changed"] = await imp.store_endpoint_software(db, plan, user_id=owner.id)
        if _records_left_out(sync, plan):
            # #5083: the repositories this read left out (forks, archived), read by the CTEM gate.
            from app.services.ctem.scoping.scope_gate_store import LEFT_OUT_REPOSITORIES_KEY

            result[LEFT_OUT_REPOSITORIES_KEY] = dict(getattr(plan, "left_out", None) or {})
        held_due = not plan.error and bool(
            _links_changed(result.get("links"))
            or result.get("software_changed")
            or previous.get("held_recheck_pending")
        )
        if plan.error and previous.get("held_recheck_pending"):
            result["held_recheck_pending"] = True
        source_due = bool(plan.on_records and sync.section == "assets" and source_recheck_due(result, previous))
        if source_due and plan.error:
            # #3509: a provider failure keeps the recheck owed by an earlier write for the next run.
            result["source_recheck_pending"] = True
            source_due = False
        # #5700: the products this endpoint read wrote with a running version (only when its software changed).
        versions = version_recheck_products(plan, result)
        # #6335: every product it wrote: the subject_unresolved signals of any source naming one are decided again.
        written = written_recheck_products(plan, result)
        # #6607: the version recheck an earlier run left owed is taken even when this run changed no software.
        sweep = None if plan.error else VersionSweep.due(previous, read=bool(versions or written))
        if plan.error and previous.get("version_recheck_pending"):
            result["version_recheck_pending"] = previous["version_recheck_pending"]
        phases["write_seconds"] = round(time.monotonic() - written_from, 1)
        if plan.software_rows:
            result["software_rows"] = plan.software_rows
        if plan.software_error:
            # Devices synced but their software could not be read: said, never a silent zero (#1251).
            result["software_unread"] = len(plan.software_unread)
            result["software_unread_names"] = plan.software_unread_names
            result["software_error"] = plan.software_error[:500]
        audited = False
        if held_due or source_due or sweep is not None or _left_out_due(sync, plan):
            # #6358: the run's audit entry is flushed before the checkpoint commits it with the inventory:
            # a recheck cut by a worker stop keeps both, never a committed write without its audit entry.
            audited = await _log_run_audit(db, sync, owner, result, trigger=trigger)
            # #6358: the inventory is committed first: the asset lock is freed and a worker stop keeps it.
            await _checkpoint(db, sync, result, held=held_due, source=source_due, versions=sweep)
            recheck_from = time.monotonic()
            # #5083: the signal side of the run, on its own tracked pass, never on the inventory's status.
            await _signal_recheck(
                db,
                sync,
                plan,
                result,
                previous,
                held=held_due,
                source=source_due,
                versions=versions,
                written=written,
                sweep=sweep,
            )
            phases["recheck_seconds"] = round(time.monotonic() - recheck_from, 1)
            result.pop("recheck_owed", None)  # the signal side ended: what it left is in the pending flags
        # #5219: an inventory run carries no findings block: each findings source reports its own reader's run
        # on the Signals > Sources row (exposure_intake.state.last_run), never on an inventory sync.
        links_error = result.get("links", {}).get("error") if isinstance(result.get("links"), dict) else None
        if any(is_transient(e) for e in (plan.error, plan.software_error, links_error)):
            # #2629: a timeout or a throttle passes by itself: the scheduler retries within the hour.
            result["transient"] = True
        if not audited:
            await _log_run_audit(db, sync, owner, result, trigger=trigger)
        return result
    finally:
        ended = datetime.now(UTC)
        result["ended_at"] = ended.isoformat()
        sync.last_run_at = ended
        sync.last_result = dict(result)
        await _stop(heartbeat)
        await _release_lock(sync_id)


async def _log_run_audit(
    db: AsyncSession, sync: OrganizationContextSync, owner: User, result: dict[str, Any], *, trigger: str
) -> bool:
    """Flush the audit entry of an inbound run that wrote or failed; answers whether one was written.

    #6358: called before the checkpoint commits the inventory, so a recheck cut after it never leaves a
    committed write without its audit entry; otherwise at the end of the run.
    """
    from app.services.audit import log_audit

    if not (
        result["version"] is not None
        or result.get("rows_written")
        or result.get("missing")  # #6723: a run that only marked records wrote nothing else
        or result["error"]
        or result.get("software_error")
    ) or not _session_usable(db):
        # #4329: never on a session left to roll back: its flush would only raise PendingRollbackError.
        return False
    await log_audit(
        db,
        user=owner,
        action="trigger",
        entity_type="organization_context_sync",
        entity_id=sync.id,
        entity_name=f"{sync.section} from {sync.source}",
        summary=(
            f"Organization sync of {sync.section} from {sync.source} ({trigger}): "
            + (
                f"failed: {result['error']}"
                if result["error"]
                else f"{result['added']} added, {result['updated']} updated, {result['removed']} removed, "
                + (f"version {result['version']}" if result["version"] is not None else "written to the asset records")
                + (
                    f"; software of {result['software_unread']} device(s) unreadable: {result['software_error']}"
                    if result.get("software_error")
                    else ""
                )
            )
        )[:500],
        details={**result, "trigger": trigger},
    )
    return True


async def _run_outbound(
    db: AsyncSession, sync: OrganizationContextSync, owner: User, result: dict[str, Any], *, trigger: str
) -> None:
    """An outbound run (#1134 S3): the platform follows the profile; counts are the platform's rows."""
    from app.services import exposure_distribution as distribution
    from app.services.audit import log_audit
    from app.services.inventory import outbound

    previous = sync.last_result if isinstance(sync.last_result, dict) else {}
    started = time.monotonic()
    plan, ids = await outbound.run_outbound(db, sync, user_id=owner.id, apply=True)
    sync.outbound_ids = ids
    result["direction"] = "outbound"
    stats = distribution.run_stats(sync, plan)
    if stats is not None:
        # #4645: what the run did with its findings, the record the destination health and admin view read.
        distribution.observe(stats, time.monotonic() - started)
        result["distribution"] = distribution.distribution_block(stats, previous.get("distribution"), datetime.now(UTC))
        if stats.error and stats.error_kind == "connection":
            # #6357: a dropped connection passes by itself: the run is tried again within the hour (#2629) and
            # resumes at the page it stopped on, instead of waiting for the next scheduled run.
            result["transient"] = True
        if stats.supported and not stats.error and stats.in_scope == 0:
            # #5136: a run that found nothing says why (the layer, then what each filter removed).
            from app.services.organization import profile as org_context

            current = await org_context.current_version(db)
            result["distribution"]["zero"] = await distribution.explain_zero(
                db, getattr(current, "organization_id", None), dict(sync.filters or {})
            )
    result["added"], result["updated"], result["removed"] = len(plan.create), len(plan.update), len(plan.delete)
    result["skipped_platform_rows"] = len(plan.skipped)
    if deletions := plan.deletions():
        result["deletions"] = deletions
    if plan.error:
        # #5082: an outbound refusal names its field after the accepted values; 500 characters hid it.
        result["error"] = plan.error[:OUTBOUND_ERROR_CAP]
        if _pausing(plan.error):
            sync.paused_reason = plan.error[:500]
    if result["error"] or result["added"] or result["updated"] or result["removed"]:
        await log_audit(
            db,
            user=owner,
            action="trigger",
            entity_type="organization_context_sync",
            entity_id=sync.id,
            entity_name=f"{sync.section} to {sync.source}",
            summary=(
                f"Outbound organization sync of {sync.section} to {sync.source} ({trigger}): "
                + (
                    f"failed: {result['error']}"
                    if result["error"]
                    else f"{result['added']} created, {result['updated']} updated, {result['removed']} deleted"
                )
            )[:500],
            details={**result, "trigger": trigger, "plan": plan.summary()},
        )


#: Rows of each plan list an outbound preview names; the rest are counted.
PREVIEW_SAMPLE = 20
#: Rows of each plan list one preview page names (``page`` 1 and on): every row is reachable by paging.
PREVIEW_PAGE = 500


async def preview_outbound(db: AsyncSession, sync: OrganizationContextSync, *, page: int = 0) -> dict[str, Any]:
    """What an outbound run of *sync* would write now, planned as its run-as user; nothing written.

    The plan comes from the run's own planner with ``apply=False`` (the read of the platform included),
    so it is the plan the next run would apply. A disabled or paused sync is planned too: the preview is
    how an administrator checks one before re-enabling it. Each plan list is sampled to
    :data:`PREVIEW_SAMPLE` rows next to its full count; *page* 1 and on names rows
    ``[(page - 1) * PREVIEW_PAGE, page * PREVIEW_PAGE)`` of every list instead, and ``next_page`` says
    whether a list holds more (OpenCRQ-Platform/opencrq#769: an administrator reads every update target).
    """
    from app.services.inventory import outbound

    if (getattr(sync, "direction", None) or "inbound") != "outbound":
        return {"error": "an inbound sync: preview it with run_inventory_import (apply false)."}
    owner, reason = await _owner(db, sync)
    if owner is None:
        return {"error": reason}
    plan, _ids = await outbound.run_outbound(db, sync, user_id=owner.id, apply=False)
    summary = plan.summary()
    start, size = ((page - 1) * PREVIEW_PAGE, PREVIEW_PAGE) if page > 0 else (0, PREVIEW_SAMPLE)
    counts: dict[str, int] = {}
    sample: dict[str, Any] = {}
    for key, value in summary.items():
        if isinstance(value, list):
            counts[key] = len(value)
            if value[start : start + size]:
                sample[key] = value[start : start + size]
        elif key != "error" and value not in (None, "", {}):
            sample[key] = value
    paged = {"page": page, "next_page": page + 1 if any(n > start + size for n in counts.values()) else None}
    return {
        "preview": True,
        "written": False,
        "run_as_user_id": str(owner.id),
        "counts": counts,
        "plan": sample,
        **(paged if page > 0 else {"sampled_to": PREVIEW_SAMPLE}),
        "error": plan.error or None,
    }


async def section_syncs(db: AsyncSession) -> list[OrganizationContextSync]:
    """Every enabled, unpaused, repeating section sync, in the order they were saved (what ``all`` runs).

    A Once sync runs only at its save or through its own Run now: Sync all never re-runs it (#5308).
    """
    return list(
        (
            await db.execute(
                select(OrganizationContextSync)
                .where(
                    OrganizationContextSync.enabled.is_(True),
                    OrganizationContextSync.paused_reason == "",
                    OrganizationContextSync.section != ALL_SECTIONS,
                    OrganizationContextSync.frequency != ONCE,
                )
                .order_by(OrganizationContextSync.created_at)
            )
        )
        .scalars()
        .all()
    )


async def run_now(db: AsyncSession, sync: OrganizationContextSync, *, trigger: str) -> dict[str, Any]:
    """Run *sync* now: one section, or every enabled section sync for ``all`` (the caller commits)."""
    if sync.section != ALL_SECTIONS:
        return await run_sync(db, sync, trigger=trigger)
    totals: dict[str, Any] = {"added": 0, "updated": 0, "removed": 0, "version": None, "error": None, "runs": 0}
    errors: list[str] = []
    for member in await section_syncs(db):
        outcome = await run_sync(db, member, trigger=f"{trigger}, sync all")
        if outcome.get("skipped"):
            continue
        totals["runs"] += 1
        for key in ("added", "updated", "removed"):
            totals[key] += outcome[key]
        totals["version"] = outcome["version"] or totals["version"]
        if outcome["error"]:
            errors.append(f"{member.section} from {member.source}: {outcome['error']}")
        if outcome.get("transient"):
            totals["transient"] = True
    totals["error"] = "; ".join(errors)[:500] or None
    sync.last_run_at = datetime.now(UTC)
    sync.last_result = totals
    return totals


async def run_due_syncs(db: AsyncSession, *, now: datetime | None = None) -> int:
    """Run every due sync, called by the scheduler tick; answers how many ran.

    Each sync commits on its own, so one that fails never undoes another.
    """
    now = now or datetime.now(UTC)
    try:
        if await queue_overdue(db, now=now):
            await db.commit()
    except Exception as exc:  # the repair never stops the due syncs
        logger.warning("Overdue organization syncs not queued: %s", format_exception_message(exc))
        await db.rollback()
    due_ids = list(
        (
            await db.execute(
                select(OrganizationContextSync.id)
                .where(
                    OrganizationContextSync.enabled.is_(True),
                    OrganizationContextSync.paused_reason == "",
                    OrganizationContextSync.next_run_at.is_not(None),
                    OrganizationContextSync.next_run_at <= now,
                )
                .order_by(OrganizationContextSync.next_run_at)
            )
        )
        .scalars()
        .all()
    )
    ran = 0
    for sync_id in due_ids:
        sync = await db.get(OrganizationContextSync, sync_id)
        if sync is None:
            continue
        prior = _prior_attempts(sync)
        started = datetime.now(UTC)
        try:
            outcome = await run_now(db, sync, trigger="schedule" if not prior else f"retry {prior + 1}")
            if isinstance(outcome, dict) and outcome.get("skipped"):
                # #4329: another run of this sync holds its lock (a run still alive, or the lock of a worker that
                # died, which expires within LOCK_SECONDS): this tick ran nothing, so it neither records a result nor
                # spends the schedule; the sync is tried again after the first retry delay.
                sync.next_run_at = now + RETRY_DELAYS[0]
                await db.commit()
                continue
            # #2629: a transient failure retries within the hour instead of waiting for the next day.
            result = dict(sync.last_result or outcome or {})
            sync.next_run_at = schedule_after(sync, result, prior_attempts=prior, now=now)
            sync.last_result = result
            await db.commit()
            ran += 1
        except (Exception, asyncio.CancelledError) as exc:  # one sync never stops the others
            interrupted = is_interrupted(exc)
            if interrupted:
                logger.warning(
                    "Organization sync %s interrupted (worker shutdown), retried: %s",
                    sync_id,
                    format_exception_message(exc) or type(exc).__name__,
                )
            else:
                logger.error("Organization sync %s failed: %s", sync_id, format_exception_message(exc), exc_info=True)
            try:
                await _record_failure(db, sync_id, exc, interrupted=interrupted, prior=prior, started=started, now=now)
            except Exception:
                if not isinstance(exc, asyncio.CancelledError):
                    raise
                # #4329: the shutdown may close the database too: the retry is lost, the shutdown is not held up.
                logger.warning(
                    "Organization sync %s: the interrupted run could not be recorded", sync_id, exc_info=True
                )
            if isinstance(exc, asyncio.CancelledError):
                raise  # #4329: the retry is recorded; the worker's shutdown goes on
    return ran


async def _record_failure(
    db: AsyncSession,
    sync_id: uuid.UUID,
    exc: BaseException,
    *,
    interrupted: bool,
    prior: int,
    started: datetime,
    now: datetime,
) -> None:
    """Roll back a run that raised and record its failure, or its interruption (#4329), on the sync row; commits."""
    await db.rollback()
    failed = await db.get(OrganizationContextSync, sync_id)
    if failed is None:
        return
    # The failure is said with its message, and a timeout or a dropped connection retries (#2629).
    result: dict[str, Any] = {
        "added": 0,
        "updated": 0,
        "removed": 0,
        "version": None,
        "error": f"{type(exc).__name__}: {format_exception_message(exc)}"[:500],
        "transient": is_transient(exc),
        "started_at": started.isoformat(),
    }
    previous = dict(failed.last_result) if isinstance(failed.last_result, dict) else {}
    # #6358: how an earlier run was retried or queued is never this run's: a cut never inherits a spent budget.
    for key in _RUN_STATE_FIELDS:
        previous.pop(key, None)
    if interrupted and _committed_since(previous, started):
        # #6358: the cut came after this run's inventory checkpoint: the inventory is written and the run
        # finished; only its signal side was cut, and stays owed to the next run (the pending flags the
        # checkpoint wrote). Never an error, never a retry: the schedule takes over.
        previous["recheck_interrupted_at"] = datetime.now(UTC).isoformat()
        owed_value = previous.get("recheck_owed")
        owed: dict[str, Any] = owed_value if isinstance(owed_value, dict) else {}
        if owed.get("held"):
            previous["held_recheck_pending"] = True
        if owed.get("source"):
            previous["source_recheck_pending"] = True
        if owed.get("versions") and not previous.get("version_recheck_pending"):
            previous["version_recheck_pending"] = True
        previous.pop("error", None)
        failed.last_result = previous
        failed.next_run_at = next_run(failed, now)
        await db.commit()
        return
    if interrupted:
        # #4329: a worker shutdown cut the run; its writes were one transaction, rolled back: nothing
        # half-written, so the run is retried within the hour, never recorded as the sync's failure.
        # #5592: the cut run never finished, so the last run the sync records stays the previous one, whole
        # (its counts, its ``distribution`` block with its history, its ``last_run_at``): the run only adds
        # that it was interrupted, when, and when it is retried.
        result = {
            **previous,
            "error": INTERRUPTED_ERROR,
            "interrupted": True,
            "interrupted_at": datetime.now(UTC).isoformat(),
            "transient": True,
            "started_at": started.isoformat(),
        }
    else:
        result.pop("interrupted", None)
        failed_block = failure_distribution(previous.get("distribution"), result["error"], datetime.now(UTC))
        if failed_block is not None:
            # #5592: a failed run of a destination keeps the previous counts and history, its error beside them.
            result["distribution"] = failed_block
    # #3509: a recheck the last committed run owed survives this failure.
    keep_source_recheck_owed(failed.section, result, previous)
    if isinstance(exc, records_busy_error()):
        # #4190, #5131: another writer held the organization's asset lock. The sync is queued behind it,
        # never failed: the last run it records stays the previous one, and it runs again at the next tick
        # after BUSY_RETRY.
        previous["queued_behind_writer"] = True
        failed.last_result = previous
        failed.next_run_at = now + BUSY_RETRY
        await db.commit()
        return
    failed.next_run_at = schedule_after(failed, result, prior_attempts=prior, now=now)
    if not interrupted:
        # #4329: when the run ended, never the tick that started it. An interrupted run keeps the previous run's
        # ``ended_at`` and ``last_run_at`` (#5592): "Ran ... ago" names the last run that finished.
        ended = datetime.now(UTC)
        result["ended_at"] = ended.isoformat()
        failed.last_run_at = ended
    failed.last_result = result
    await db.commit()


def _committed_since(previous: dict[str, Any], started: datetime) -> bool:
    """#6358: whether *previous* is the inventory checkpoint of the run that started at *started*."""
    stamp = previous.get("inventory_committed_at")
    if not stamp:
        return False
    try:
        return datetime.fromisoformat(str(stamp)) >= started
    except ValueError:
        return False


def overdue(sync: Any, now: datetime) -> bool:
    """#6358: whether a repeating sync went too long without a finished run and is not queued soon (pure).

    Its last finished run (``last_run_at``, which a cut run never moves) is older than
    :data:`OVERDUE_AFTER` for its frequency, its next run is more than :data:`OVERDUE_RETRY` away, and
    its last attempt started over :data:`OVERDUE_RETRY` ago. A sync whose last run failed for a reason
    of its own (not transient) is left to its schedule: running it again would only fail again.
    """
    window = OVERDUE_AFTER.get(str(getattr(sync, "frequency", "") or ""))
    if window is None or not getattr(sync, "enabled", False) or str(getattr(sync, "paused_reason", "") or ""):
        return False
    if getattr(sync, "section", None) == ALL_SECTIONS:
        return False
    last_run = getattr(sync, "last_run_at", None)
    if last_run is not None and now - last_run < window:
        return False
    due = getattr(sync, "next_run_at", None)
    if due is not None and due <= now + OVERDUE_RETRY:
        return False
    last = getattr(sync, "last_result", None)
    last = last if isinstance(last, dict) else {}
    if last.get("error") and not last.get("transient"):
        return False
    attempt = last.get("interrupted_at") or last.get("started_at")
    if attempt:
        try:
            if now - datetime.fromisoformat(str(attempt)) < OVERDUE_RETRY:
                return False
        except ValueError:
            pass
    return True


def awaited_since(sync: Any, now: datetime) -> datetime | None:
    """#7317: when the last good run of a repeating *sync* started, ``None`` when nothing can be waited from it (pure).

    What its source created after that is only known at its next run. A paused sync, one whose last run failed, one
    that never finished a run or whose last one is older than :data:`OVERDUE_AFTER` is not going to bring it in.
    """
    window = OVERDUE_AFTER.get(sync.frequency)
    finished: datetime | None = sync.last_run_at
    if window is None or finished is None or now - finished >= window or sync.paused_reason:
        return None
    last = sync.last_result if isinstance(sync.last_result, dict) else {}
    if last.get("interrupted"):
        return finished  # a run a worker stop cut is retried: the last finished one stands
    if last.get("error"):
        return None
    try:
        return min(finished, datetime.fromisoformat(str(last.get("started_at"))))
    except (TypeError, ValueError):
        return finished


async def assets_awaited_since(db: AsyncSession, now: datetime) -> dict[str, datetime]:
    """#7317: per source whose asset syncs all run well, the moment since which its new assets wait for one."""
    rows = await db.execute(
        select(OrganizationContextSync).where(
            OrganizationContextSync.enabled.is_(True),
            OrganizationContextSync.section == "assets",
            OrganizationContextSync.direction == "inbound",
            OrganizationContextSync.frequency.in_(OVERDUE_AFTER),
        )
    )
    since: dict[str, list[datetime | None]] = {}
    for sync in rows.scalars():
        since.setdefault(sync.source, []).append(awaited_since(sync, now))
    return {
        source: min(starts)
        for source, found in since.items()
        if len(starts := [start for start in found if start is not None]) == len(found)
    }


async def queue_overdue(db: AsyncSession, *, now: datetime | None = None) -> int:
    """#6358: queue every overdue sync (:func:`overdue`) for this tick; answers how many. The caller commits.

    Read at every tick of :func:`run_due_syncs`, so the first tick after a release or a worker start
    repairs a sync left days behind instead of leaving it to its next daily slot.
    """
    now = now or datetime.now(UTC)
    rows = (
        (
            await db.execute(
                select(OrganizationContextSync).where(
                    OrganizationContextSync.enabled.is_(True),
                    OrganizationContextSync.paused_reason == "",
                    OrganizationContextSync.frequency != ONCE,
                    OrganizationContextSync.section != ALL_SECTIONS,
                )
            )
        )
        .scalars()
        .all()
    )
    queued = 0
    for sync in rows:
        if overdue(sync, now):
            queue_now(sync, now)
            queued += 1
            logger.warning(
                "Organization sync %s has no finished run since %s: queued again (#6358)", sync.id, sync.last_run_at
            )
    return queued


def failure_distribution(previous: Any, error: str, now: datetime) -> dict[str, Any] | None:
    """The ``distribution`` block of a destination run that raised (#5592), from the previous run's (pure).

    The counts and the history of the previous run stay, the state says ``error`` and the error is said beside
    them; ``None`` when the sync had no ``distribution`` block (not a destination, or never ran).
    """
    if not isinstance(previous, dict):
        return None
    return {**previous, "state": "error", "error": error[:500], "failed_at": now.isoformat()}
