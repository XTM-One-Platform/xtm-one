# Copyright (c) 2025-2026 Filigran SAS
#
# This file is part of the XTM One Enterprise Edition ("EE") and is
# licensed under the XTM One Enterprise Edition License (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://github.com/XTM-One-Platform/xtm-one/blob/main/LICENSE
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.

"""The platform's object counts per type, computed in the background and served from a cache (#6248).

``get_platform_overview`` (and ``query_platform_objects`` over every type at the
administrator scope) used to count the Admin Objects union while the caller
waited: one ``UNION ALL`` over every table, grouped by type, which a large
platform's primary could not finish inside its statement timeout. The counts
are now computed off the request path:

* :func:`refresh` counts each type on its own statement (no union), on a
  session of its own with a bounded statement time; a type whose exact count
  does not finish in time falls back to the planner's estimate of its table
  and is marked ``estimated``; a type that cannot be read at all keeps its
  last value and is marked ``stale``.
* The result is stored in Redis with its ``as_of`` time, so every pod and
  every request reads the same figures; a process-local copy answers when
  Redis is unreachable.
* :func:`cached` is the read path: never a query, only the stored figures with
  their age. A cold cache answers no figures and schedules a refresh.
* The worker refreshes every :data:`REFRESH_INTERVAL_SECONDS` through the
  ``platform_object_counts`` orchestration adapter, once per install (a Redis
  lease), and a read of figures older than the interval schedules one too.
  One refresh at a time per process; without Redis the lease is local to the
  process and spaced by the same period.

A failed refresh never writes a zero: it logs an error and leaves the last
figures with their age.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import String, Table, cast, func, literal, select, text
from sqlalchemy import inspect as sa_inspect
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.utils import format_exception_message

if TYPE_CHECKING:
    from app.api.v1.admin_objects import EntityArm

logger = logging.getLogger(__name__)

#: How often the figures are recomputed, and the age past which a read calls them stale.
REFRESH_INTERVAL_SECONDS = 600
#: The time one type's exact count may take before its table's estimate is used.
COUNT_STATEMENT_TIMEOUT_MS = 20_000

_CACHE_KEY = "platform_insights:object_counts"
_LEASE_KEY = "platform_insights:object_counts:lease"
#: The lease of a refresh in progress; it also spaces two refreshes by the interval.
_LEASE_SECONDS = REFRESH_INTERVAL_SECONDS - 30

#: The last figures this process stored or read, for a Redis that does not answer.
_local: dict[str, Any] | None = None
_pending: set[asyncio.Task[None]] = set()
#: When this process last took the lease without Redis (monotonic seconds): spaces refreshes locally.
_local_lease_at: float | None = None


def _decoded(raw: Any) -> dict[str, Any] | None:
    if raw is None:
        return None
    if isinstance(raw, bytes):
        raw = raw.decode()
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        return None
    return value if isinstance(value, dict) else None


async def _read_store() -> dict[str, Any] | None:
    global _local
    try:
        from app.core.redis import redis_client

        client = await redis_client()
        stored = _decoded(await client.get(_CACHE_KEY))
    except Exception as exc:
        logger.debug("Object counts: Redis not read, the local copy answers: %s", format_exception_message(exc))
        return _local
    if stored is not None:
        _local = stored
    return stored or _local


async def _write_store(value: dict[str, Any]) -> None:
    global _local
    _local = value
    try:
        from app.core.redis import redis_client

        client = await redis_client()
        await client.set(_CACHE_KEY, json.dumps(value))
    except Exception as exc:
        logger.warning("Object counts: computed but not stored in Redis: %s", format_exception_message(exc))


async def take_lease() -> bool:
    """Whether this process refreshes now: once per lease for the whole install.

    Without Redis the lease falls back to this process alone, once per lease period,
    so an unreachable Redis never lets every request start a refresh.
    """
    global _local_lease_at
    try:
        from app.core.redis import redis_client

        client = await redis_client()
        return bool(await client.set(_LEASE_KEY, "1", nx=True, ex=_LEASE_SECONDS))
    except Exception:
        now = time.monotonic()
        if _local_lease_at is not None and now - _local_lease_at < _LEASE_SECONDS:
            return False
        _local_lease_at = now
        return True


def _table(model: type) -> Table:
    """The mapped table of an arm's model."""
    table: object = sa_inspect(model).local_table
    if not isinstance(table, Table):
        raise TypeError(f"{model.__name__} is not mapped to a table")
    return table


async def _count_arm(session: AsyncSession, arm: EntityArm) -> tuple[int, bool]:
    """``(count, estimated)`` of one type: its exact count, else its table's planner estimate."""
    model = arm.model
    statement = select(func.count()).select_from(model)
    if arm.where is not None:
        statement = statement.where(arm.where())
    try:
        async with session.begin_nested():
            await session.execute(text(f"SET LOCAL statement_timeout = {int(COUNT_STATEMENT_TIMEOUT_MS)}"))
            return int(await session.scalar(statement) or 0), False
    except Exception as exc:
        if arm.where is not None:
            # A filtered type has no table-wide estimate that means anything: no figure.
            raise
        logger.warning(
            "Object counts: exact count of %s did not finish, the planner estimate is used: %s",
            arm.label,
            format_exception_message(exc),
        )
    table_name = _table(model).fullname
    estimate = await session.scalar(
        text("SELECT GREATEST(reltuples, 0)::bigint FROM pg_class WHERE oid = to_regclass(:table)"),
        {"table": table_name},
    )
    if estimate is None:
        raise LookupError(f"no planner estimate for {table_name}")
    return int(estimate), True


async def owned_counts(db: AsyncSession, user_id: Any) -> dict[str, int]:
    """The caller's own objects per type, one statement per table on its owner column (no union).

    Types with no object are left out, as the grouped union left them out.
    """
    from app.api.v1.admin_objects import active_entity_arms

    counts: dict[str, int] = {}
    for arm in active_entity_arms().values():
        owner_column = _table(arm.model).c.user_id
        # The owner as text cast to the column's own type: the column stays bare, so its index serves.
        owner = cast(literal(str(user_id), String), owner_column.type)
        statement = select(func.count()).select_from(arm.model).where(owner_column == owner)
        if arm.where is not None:
            statement = statement.where(arm.where())
        count = int(await db.scalar(statement) or 0)
        if count:
            counts[arm.label] = count
    return counts


async def refresh() -> dict[str, Any]:
    """Count every type this deployment offers, one statement each, and store the figures.

    A type that cannot be read keeps its previous figure (marked stale), never a zero.
    """
    from app.api.v1.admin_objects import active_entity_arms
    from app.core.database import async_session

    previous = await _read_store() or {}
    previous_counts: dict[str, int] = dict(previous.get("counts") or {})
    counts: dict[str, int] = {}
    estimated: list[str] = []
    stale: list[str] = []
    errors: dict[str, str] = {}
    started = datetime.now(UTC)
    try:
        async with async_session() as session:
            for arm in active_entity_arms().values():
                try:
                    counts[arm.label], approximate = await _count_arm(session, arm)
                    if approximate:
                        estimated.append(arm.label)
                except Exception as exc:
                    errors[arm.label] = format_exception_message(exc)
                    if arm.label in previous_counts:
                        counts[arm.label] = int(previous_counts[arm.label])
                        stale.append(arm.label)
                    await session.rollback()
            await session.rollback()
    except Exception as exc:
        logger.error("Object counts: refresh failed, the last figures are kept: %s", format_exception_message(exc))
        return previous
    if errors:
        logger.error("Object counts: %d type(s) not counted, last figures kept: %s", len(errors), errors)
    value = {
        "as_of": started.isoformat(),
        "counts": counts,
        "estimated": sorted(estimated),
        "stale": sorted(stale),
    }
    await _write_store(value)
    return value


async def refresh_with_lease() -> None:
    """:func:`refresh` when this process holds the lease; errors are logged, never raised."""
    try:
        if await take_lease():
            await refresh()
    except Exception as exc:
        logger.error("Object counts: background refresh failed: %s", format_exception_message(exc))


def refresh_soon() -> None:
    """Schedule :func:`refresh_with_lease` in a task of its own: the caller never waits on it.

    One refresh at a time per process: a call while one is in flight schedules nothing.
    """
    if any(not task.done() for task in _pending):
        return
    try:
        task = asyncio.get_running_loop().create_task(refresh_with_lease(), name="platform-object-counts")
    except RuntimeError:
        return
    _pending.add(task)
    task.add_done_callback(_pending.discard)


def _age_seconds(as_of: str | None, now: datetime) -> float | None:
    if not as_of:
        return None
    try:
        stamp = datetime.fromisoformat(as_of)
    except ValueError:
        return None
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=UTC)
    return max(0.0, (now - stamp).total_seconds())


async def cached(*, now: datetime | None = None) -> dict[str, Any]:
    """The stored figures with their age; never a query. A cold or old cache schedules a refresh.

    ``counts`` is ``None`` until a first refresh finished (never zeros).
    """
    now = now or datetime.now(UTC)
    stored = await _read_store()
    age = _age_seconds((stored or {}).get("as_of"), now)
    if stored is None or age is None or age > REFRESH_INTERVAL_SECONDS:
        refresh_soon()
    if stored is None:
        return {"counts": None, "as_of": None, "age_seconds": None, "estimated": [], "stale_types": []}
    return {
        "counts": dict(stored.get("counts") or {}),
        "as_of": stored.get("as_of"),
        "age_seconds": int(age) if age is not None else None,
        "estimated": list(stored.get("estimated") or []),
        "stale_types": list(stored.get("stale") or []),
    }


def caveat(snapshot: dict[str, Any]) -> str | None:
    """The sentence an answer carries about where its object counts come from, if any."""
    if snapshot["counts"] is None:
        return (
            "The object counts per type are computed in the background and none is ready yet: "
            "say they are not available now, never zero."
        )
    parts = [f"The object counts per type are as of {snapshot['as_of']} (computed in the background)."]
    if snapshot["estimated"]:
        parts.append(f"Estimated from the table statistics: {', '.join(snapshot['estimated'])}.")
    if snapshot["stale_types"]:
        parts.append(f"Not recounted at the last refresh, older figure kept: {', '.join(snapshot['stale_types'])}.")
    return " ".join(parts)
