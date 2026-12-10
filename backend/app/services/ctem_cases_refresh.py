# SPDX-License-Identifier: Apache-2.0

"""CTEM cases kept current with no user action (dev-docs/ctem-cases.md section 4.3).

Cases are inferred from the source products, so nobody presses a button to
see them move. Two paths run the source recompute
(``ctem_cases_source.recompute_for_user``, unchanged: merge only, a narrower
view never closes or shrinks a case, an outage writes nothing):

- the scheduled pass, on the autonomous tick, once per
  ``cases_recompute.interval_minutes`` of the organization profile (default
  15, minimum 5): with the identity that owns the CTEM loop, the run-as users
  of the CTEM loop fleet's automations, else each user who opened Cases in the
  last ``VIEWER_DAYS`` days, each with their own stored credentials;
- the page open: a viewer whose last recompute is older than the interval gets
  one in the background with their own credentials (the same one-per-minute
  slot as the route), and the list re-reads it in place.

Every recompute writes its freshness (when it ran, the products that did not
answer) so the list shows "Updated 4 min ago" and, after an outage, a muted
line instead of a toast. Rules only, no model call.

One recompute at a time per organization and vertical, across pods (#1953):
every path goes through :func:`recompute_as`, which takes
:func:`recompute_lock`; a recompute that finds it held writes nothing and
answers ``busy`` (the scheduled pass counts it skipped, the page open retries
at its next open, the route answers 409). Concurrent recomputes upserted the
same ``system`` signal rows and waited on each other until the statement
timeout, so none of them wrote anything.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.utils import format_exception_message

logger = logging.getLogger(__name__)

#: A viewer of Cases is a recompute identity of the scheduled pass for this many days.
VIEWER_DAYS = 14
#: Most identities one scheduled pass recomputes with (the newest viewers first).
MAX_IDENTITIES = 20
#: The interval when the profile sets none.
DEFAULT_INTERVAL_MINUTES = 15
MIN_INTERVAL_MINUTES = 5

_PASS_SLOT = "ctem:cases:recompute-pass:{vertical}"  # noqa: S105 (a Redis key, not a secret)
_VIEWERS = "ctem:cases:viewers:{vertical}"
_FRESHNESS = "ctem:cases:freshness:{vertical}"
_VIEWER_LAST = "ctem:cases:viewer-recompute:{user_id}:{vertical}"
_RECOMPUTE_LOCK = "ctem:cases:recompute-lock:{organization_id}:{vertical}"
#: Set by a purge that ended without a resync (#2583 note of 27 Nov 2026): no scheduled or page-open
#: recompute until it expires, so the purge is not undone one interval later without anyone asking.
_HELD_AFTER_PURGE = "ctem:cases:recompute-held-after-purge"
#: The recompute lock frees itself after this long, should its holder die without releasing it.
RECOMPUTE_LOCK_SECONDS = 10 * 60

#: Background recomputes started on page open, kept referenced until they end.
_running: set[asyncio.Task[Any]] = set()


async def _redis() -> Any:
    from app.core.redis import redis_client

    return await redis_client()


async def interval_minutes(db: AsyncSession) -> int:
    """The profile's ``cases_recompute.interval_minutes`` (at least five), else the default."""
    from app.services import organization_context as org_context
    from app.services.organizations import get_primary

    try:
        primary = await get_primary(db)
        if primary is None:
            return DEFAULT_INTERVAL_MINUTES
        row = await org_context.current_version(db, primary.id)
        profile = org_context.cached_profile(row) if row else org_context.parse_profile({})
        return max(MIN_INTERVAL_MINUTES, int(profile.cases_recompute.interval_minutes))
    except Exception as exc:  # an unreadable profile keeps the default cadence
        logger.info("CTEM cases refresh: interval unreadable: %s", format_exception_message(exc))
        return DEFAULT_INTERVAL_MINUTES


# ── who the scheduled pass reads as ─────────────────────────────────────


async def loop_fleet_run_as(db: AsyncSession) -> list[str]:
    """The run-as users of the enabled automations of the members of every fleet running CTEM cases (#1966)."""
    from app.models.assignment import Assignment
    from app.models.fleet import Fleet, FleetMember
    from app.services.ctem_case_routing import case_fleets

    fleet_ids = [uuid.UUID(f.fleet_id) for f in await case_fleets(db) if f.active]
    if not fleet_ids:
        return []
    rows = await db.execute(
        select(Assignment.run_as_user_id)
        .join(FleetMember, FleetMember.agent_id == Assignment.agent_id)
        .join(Fleet, Fleet.id == FleetMember.fleet_id)
        .where(
            Fleet.id.in_(fleet_ids),
            Assignment.enabled.is_(True),
            Assignment.run_as_user_id.is_not(None),
        )
    )
    return list(dict.fromkeys(str(user_id) for user_id in rows.scalars().all() if user_id))


async def note_viewer(user_id: str, vertical: str, now: float | None = None) -> None:
    """Remember that *user_id* opened Cases (the fallback identities of the scheduled pass)."""
    try:
        client = await _redis()
        key = _VIEWERS.format(vertical=vertical)
        stamp = now if now is not None else time.time()
        await client.zadd(key, {str(user_id): stamp})
        await client.zremrangebyscore(key, 0, stamp - VIEWER_DAYS * 86400)
    except Exception:  # no Redis: the scheduled pass falls back to the fleet's run-as only
        logger.debug("CTEM cases refresh: viewer not noted, Redis unavailable")


async def recent_viewers(vertical: str, now: float | None = None) -> list[str]:
    """The users who opened Cases in the last ``VIEWER_DAYS`` days, newest first."""
    try:
        client = await _redis()
        stamp = now if now is not None else time.time()
        found = await client.zrevrangebyscore(_VIEWERS.format(vertical=vertical), stamp, stamp - VIEWER_DAYS * 86400)
        return [v.decode() if isinstance(v, bytes) else str(v) for v in found]
    except Exception:
        return []


async def pass_identities(db: AsyncSession, vertical: str) -> list[str]:
    """The fleet's run-as users when set, else the recent viewers; at most ``MAX_IDENTITIES``."""
    owners = await loop_fleet_run_as(db)
    return (owners or await recent_viewers(vertical))[:MAX_IDENTITIES]


# ── freshness ────────────────────────────────────────────────────────────


def outage_products(answer: dict[str, Any]) -> list[str]:
    """The products of a recompute's ``missing`` that did not answer as a product (#1852).

    A product that rejected one identity's token, or one the identity has no
    credentials for, is that identity's failure, not an outage: the shared
    freshness line every viewer reads never names it.
    """
    from app.services.ctem_cases_source import IDENTITY_REASONS

    reasons = answer.get("reasons") or {}
    return [p for p in answer.get("missing") or [] if reasons.get(p) not in IDENTITY_REASONS]


async def record_freshness(vertical: str, answer: dict[str, Any], at: datetime) -> None:
    """Keep when the cases were last recomputed and, after an outage, which product did not answer."""
    if not answer.get("applied") and not outage_products(answer):
        return  # only this identity could not read: the shared line keeps what it said
    try:
        client = await _redis()
        key = _FRESHNESS.format(vertical=vertical)
        raw = await client.get(key)
        current = json.loads(raw) if raw else {}
        if answer.get("applied"):
            current["updated_at"] = at.isoformat()
            current["missing"] = []
            current["missing_at"] = None
        else:
            current["missing"] = outage_products(answer)
            current["missing_at"] = at.isoformat()
        await client.set(key, json.dumps(current))
    except Exception:
        logger.debug("CTEM cases refresh: freshness not recorded, Redis unavailable")


async def freshness(vertical: str) -> dict[str, Any]:
    """``{updated_at, missing, missing_at}``: the last applied recompute and the last outage after it."""
    empty: dict[str, Any] = {"updated_at": None, "missing": [], "missing_at": None}
    try:
        client = await _redis()
        raw = await client.get(_FRESHNESS.format(vertical=vertical))
        return {**empty, **(json.loads(raw) if raw else {})}
    except Exception:
        return empty


# ── one recompute at a time ──────────────────────────────────────────────


@asynccontextmanager
async def recompute_lock(organization_id: uuid.UUID | str, vertical: str) -> AsyncIterator[bool]:
    """Hold the organization's recompute lock for *vertical*; yields False when another holder has it.

    A Redis key with a token and a TTL (:data:`RECOMPUTE_LOCK_SECONDS`), shared by
    every pod. Without Redis the lock yields True: the recompute runs, as before.
    """
    key = _RECOMPUTE_LOCK.format(organization_id=organization_id, vertical=vertical)
    token = uuid.uuid4().hex
    client: Any = None
    try:
        client = await _redis()
        taken = bool(await client.set(key, token, nx=True, ex=RECOMPUTE_LOCK_SECONDS))
    except Exception:
        logger.debug("CTEM cases refresh: recompute lock not taken, Redis unavailable")
        client, taken = None, True
    if client is None or not taken:
        yield taken
        return
    try:
        yield True
    finally:
        try:
            held = await client.get(key)
            if (held.decode() if isinstance(held, bytes) else held) == token:
                await client.delete(key)
        except Exception:  # the TTL frees it
            logger.debug("CTEM cases refresh: recompute lock not released, Redis unavailable")


async def recompute_running() -> bool:
    """Whether a source recompute of the cases holds its lock now, in any organization or vertical (#4592).

    Read by a case write that waited on a row lock: the Busy answer then names the recompute.
    Without Redis the holder is unknown: False, and the answer stays generic.
    """
    try:
        client = await _redis()
        pattern = _RECOMPUTE_LOCK.format(organization_id="*", vertical="*")
        async for _key in client.scan_iter(match=pattern, count=100):
            return True
    except Exception:
        logger.debug("CTEM cases refresh: recompute lock unreadable, Redis unavailable")
    return False


def busy_answer(vertical: str) -> dict[str, Any]:
    """The answer of a recompute that found another one running: nothing written."""
    return {"vertical": vertical, "applied": False, "busy": True, "missing": [], "reasons": {}}


# ── the two paths ────────────────────────────────────────────────────────


async def recompute_as(db: AsyncSession, *, organization_id: uuid.UUID, user_id: str, vertical: str) -> dict[str, Any]:
    """One source recompute as *user_id*, its freshness and the viewer's stamp recorded.

    Answers :func:`busy_answer` without reading anything when another recompute
    of the organization's cases runs (#1953).
    """
    from app.services import ctem_cases_source as source

    now = datetime.now(UTC)
    async with recompute_lock(organization_id, vertical) as held:
        if not held:
            logger.info("CTEM cases recompute as %s skipped: another recompute is running", user_id)
            return busy_answer(vertical)
        answer = await source.recompute_for_user(
            db, organization_id=organization_id, user_id=user_id, vertical=vertical
        )
    await record_freshness(vertical, answer, now)
    try:
        client = await _redis()
        await client.set(_VIEWER_LAST.format(user_id=user_id, vertical=vertical), str(now.timestamp()))
    except Exception:
        logger.debug("CTEM cases refresh: viewer stamp not kept, Redis unavailable")
    return answer


async def hold_after_purge(minutes: int) -> None:
    """A purge without a resync ended: no recompute (scheduled or on page open) for *minutes*.

    A manual recompute or a resync still runs; the next scheduled pass after the hold reads the
    sources again, under their switches.
    """
    try:
        client = await _redis()
        await client.set(_HELD_AFTER_PURGE, "1", ex=max(1, minutes) * 60)
    except Exception:
        logger.warning("CTEM cases recompute not held after a purge: Redis unavailable")


async def held_after_purge() -> bool:
    """Whether a purge without a resync holds the automatic recomputes now."""
    try:
        client = await _redis()
        return bool(await client.exists(_HELD_AFTER_PURGE))
    except Exception:
        return False


async def pass_due(vertical: str, minutes: int) -> bool:
    """Take the pass slot for this interval; True when this tick runs it (or Redis is unavailable)."""
    if await held_after_purge():
        return False
    try:
        client = await _redis()
        return bool(await client.set(_PASS_SLOT.format(vertical=vertical), "1", nx=True, ex=minutes * 60))
    except Exception:  # no Redis: the pass runs; recompute is merge-only and idempotent
        return True


#: #4063: the identities a scheduled pass stopped at its deadline did not reach, resumed by the next cycle.
_LEFT_IDENTITIES = "ctem:cases:recompute-pass-left:{vertical}"


async def _pass_left(vertical: str) -> list[str] | None:
    """#4063: the identities a stopped pass left, or None when no pass stopped. Never raises."""
    try:
        client = await _redis()
        raw = await client.get(_LEFT_IDENTITIES.format(vertical=vertical))
    except Exception:
        return None
    if raw is None:
        return None
    try:
        left = json.loads(raw.decode() if isinstance(raw, bytes) else raw)
    except ValueError:
        return None
    return [str(user_id) for user_id in left] if isinstance(left, list) else None


async def _keep_pass_left(vertical: str, left: list[str], minutes: int) -> None:
    """#4063: keep the identities left by a stopped pass (empty: forget them). Never raises."""
    try:
        client = await _redis()
        key = _LEFT_IDENTITIES.format(vertical=vertical)
        if left:
            await client.set(key, json.dumps(left), ex=max(1, minutes) * 60)
        else:
            await client.delete(key)
    except Exception:
        logger.debug("CTEM cases refresh: the identities left by a stopped pass not kept, Redis unavailable")


async def scheduled_pass(
    db: AsyncSession, *, vertical: str = "cyber", deadline: float | None = None
) -> dict[str, Any] | None:
    """The tick's recompute of the shared cases; ``None`` when not due or not XTM One.

    *deadline* (a ``time.monotonic()`` value, #4063) is read before every identity: past it the
    pass stops, keeps the identities it did not reach (counted ``deferred``) and the next cycle
    recomputes them before the interval slot is taken again, so a large case set never runs the
    pass into its cancellation.
    """
    from app.core.config import settings
    from app.services.organizations import get_primary

    if settings.is_copilot_like:
        return None
    if deadline is not None and time.monotonic() >= deadline:
        return None
    primary = await get_primary(db)
    if primary is None:
        return None
    minutes = await interval_minutes(db)
    left = await _pass_left(vertical)
    if left is not None and not await held_after_purge():
        identities = left
    elif await pass_due(vertical, minutes):
        identities = await pass_identities(db, vertical)
    else:
        return None
    counts: dict[str, Any] = {"identities": 0, "applied": 0, "skipped": 0}
    for index, user_id in enumerate(identities):
        if deadline is not None and time.monotonic() >= deadline:
            counts["deferred"] = len(identities) - index
            await _keep_pass_left(vertical, identities[index:], minutes)
            logger.info(
                "CTEM cases scheduled recompute stopped at its deadline: %d identit(ies) left to the next cycle",
                len(identities) - index,
            )
            return counts
        counts["identities"] += 1
        try:
            answer = await recompute_as(db, organization_id=primary.id, user_id=user_id, vertical=vertical)
        except Exception as exc:  # one identity failing never stops the others
            await db.rollback()
            logger.warning("CTEM cases scheduled recompute as %s failed: %s", user_id, format_exception_message(exc))
            counts["skipped"] += 1
            continue
        counts["applied" if answer.get("applied") else "skipped"] += 1
    if left is not None:
        await _keep_pass_left(vertical, [], minutes)
    return counts


async def viewer_due(user_id: str, vertical: str, minutes: int, now: float | None = None) -> bool:
    """Whether the viewer's last recompute is older than the interval (or never happened)."""
    if await held_after_purge():
        return False
    try:
        client = await _redis()
        raw = await client.get(_VIEWER_LAST.format(user_id=user_id, vertical=vertical))
    except Exception:
        return False  # no Redis: no stamp to trust, the scheduled pass keeps the cases current
    if raw is None:
        return True
    stamp = now if now is not None else time.time()
    try:
        return stamp - float(raw) >= minutes * 60
    except ValueError:
        return True


async def _refresh_in_background(organization_id: uuid.UUID, user_id: str, vertical: str) -> None:
    from app.core.database import async_session
    from app.services.ctem_loop_stream import case_frame, publish_case_updates

    try:
        async with async_session() as db:
            answer = await recompute_as(db, organization_id=organization_id, user_id=user_id, vertical=vertical)
        if answer.get("applied"):
            # The open list re-reads at once on the frame, in place (no toast, no spinner).
            now = datetime.now(UTC).isoformat()
            await publish_case_updates([case_frame("", "", "recomputed", now)])
    except Exception as exc:
        logger.warning("CTEM cases refresh on open as %s failed: %s", user_id, format_exception_message(exc))


async def refresh_on_open(db: AsyncSession, *, organization_id: uuid.UUID, user_id: str, vertical: str) -> bool:
    """Start a background recompute for a viewer whose last one is older than the interval; True when started."""
    from app.api.v1.ctem_cases import recompute_slot

    await note_viewer(user_id, vertical)
    if not await viewer_due(user_id, vertical, await interval_minutes(db)):
        return False
    if not await recompute_slot(user_id, vertical):
        return False
    task = asyncio.create_task(_refresh_in_background(organization_id, user_id, vertical))
    _running.add(task)
    task.add_done_callback(_running.discard)
    return True


async def _refresh_on_open_detached(organization_id: uuid.UUID, user_id: str, vertical: str) -> None:
    from app.core.database import async_session

    try:
        async with async_session() as db:
            await refresh_on_open(db, organization_id=organization_id, user_id=user_id, vertical=vertical)
    except Exception as exc:  # the list never waits on, nor fails with, the page-open check
        logger.info("CTEM cases refresh on open not checked for %s: %s", user_id, format_exception_message(exc))


def start_refresh_on_open(organization_id: uuid.UUID, user_id: str, vertical: str) -> asyncio.Task[None]:
    """:func:`refresh_on_open` off the list read, on a session of its own (#3164).

    The check (viewer stamp, profile interval, recompute slot) took ~105 ms of every list read on
    ctem.one (phase ``refresh``) although its answer never changes that read: the recompute it may
    start runs in the background and the open list re-reads on its frame.
    """
    task = asyncio.create_task(_refresh_on_open_detached(organization_id, user_id, vertical))
    _running.add(task)
    task.add_done_callback(_running.discard)
    return task
