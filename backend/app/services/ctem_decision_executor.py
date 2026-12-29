# SPDX-License-Identifier: Apache-2.0

"""CTEM Cases: agent-based decisions of a coverage case flagged when OpenAEV does not use its agent (#4391).

An organisation that runs OpenAEV injects through another executor (an EDR executor such as
Microsoft Defender for Endpoint) deploys no OpenAEV simulation agent. Its ``blind_spot``
agent-heartbeat cases were filed with "reinstall the OpenAEV agent" options; a ruling given on
one card never reached the sibling cases.

The re-scope reads how OpenAEV reaches endpoints (``ctem_case_rescope.executor_mode``, from
``/api/executors``). When the agent is not in use, every open decision of a kept agent-gap case
is flagged here, the way a retarget flags a decision (#3484, #3882): a stamped note naming the
executor and the options to file instead, ``payload.agent_not_in_use`` set, and one loop run
requested for the case, which cancels the card and files it again with executor options. A
decision already flagged is never flagged twice, and a decision filed after the case's newest
refile request (:data:`~app.services.ctem.cases.agent_decisions.REFILE_MARKER` in its ``loop_requested`` row) is the refiled card: it is
never flagged, so the daily pass writes nothing new once the loop refiled the case.

The loop's cancel of a flagged decision is the platform's ask, never a person's cancel (#4435):
``risk_facts.held_decision`` and the stall sweep leave it out, so the replacement is filed.
:func:`run_upgrade_repair` asks one loop run, once per :data:`UPGRADE_REPAIR_VERSION` at boot, for
each open case stranded before that fix: its flagged decision cancelled, no open decision of the
same key left.
"""

from __future__ import annotations

import logging
import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import func, select, text

from app.core.utils import format_exception_message
from app.services.ctem.cases import agent_decisions

logger = logging.getLogger(__name__)


#: The repair version the boot run last ran for; a new rule bumps it so the next boot runs again.
UPGRADE_REPAIR_VERSION = "4435"
#: The Redis key that records the boot repair ran for :data:`UPGRADE_REPAIR_VERSION`.
UPGRADE_MARKER_KEY = f"ctem:executor-refile-repair:{UPGRADE_REPAIR_VERSION}"
_UPGRADE_LOCK_KEY = "ctem-executor-refile-repair"
#: The ``loop_requested`` reason of the stranded-case repair; ends with :data:`~app.services.ctem.cases.agent_decisions.REFILE_MARKER`.
STRANDED_REASON = "a flagged decision was cancelled before its replacement could be filed (#4435) " + agent_decisions.REFILE_MARKER










def stranded_keys(cancelled: dict[str, datetime], newest: dict[str, datetime]) -> list[str]:
    """The keys whose newest item is the cancelled flagged decision itself (pure).

    *cancelled* maps a key to when its newest flagged cancelled item was created; *newest* maps a
    key to when its newest item of any status was created. A later item (the refiled card, open or
    answered) means the case was not stranded.
    """
    out: list[str] = []
    for key, created in cancelled.items():
        latest = newest.get(key)
        if key and (latest is None or latest <= created):
            out.append(key)
    return out


async def repair_stranded_refiles(db: Any, *, now: datetime | None = None) -> dict[str, Any]:
    """Ask one loop run for each open case whose flagged decision was cancelled and never refiled (#4435).

    A cancelled ``ctem:<x>:<case>`` item carrying :data:`~app.services.ctem.cases.agent_decisions.FLAG_KEY` and no platform-cancel marker,
    on an open case, that is still the newest item of its key (no refiled card after it, open or
    answered), strands its case. The loop request goes
    through ``loop_requests.request_loop`` (one per window). Answers the counts and the pending
    events to raise after the caller's commit.
    """
    from app.models.ctem_case import OPEN_STATES, CtemCase
    from app.models.work_item import WorkItem
    from app.services.ctem.core.system_actor import SYSTEM_ACTOR
    from app.services.ctem.scoping import case_history, loop_requests, pending_events
    from app.services.ctem.scoping.stale_decisions import case_id_of_key
    from app.services.work_item_case_decision_fold import is_platform_cancel

    at = now or datetime.now(UTC)
    pending = pending_events.PendingEvents()
    counts: dict[str, Any] = {"cancelled": 0, "stranded": 0, "requested": 0, "pending": pending}
    rows = (
        (
            await db.execute(
                select(WorkItem).where(
                    WorkItem.status == "cancelled",
                    WorkItem.correlation_key.like("ctem:%"),
                    WorkItem.payload[agent_decisions.FLAG_KEY].as_string().is_not(None),
                )
            )
        )
        .scalars()
        .all()
    )
    by_case: dict[str, dict[str, datetime]] = {}
    for row in rows:
        if is_platform_cancel(row.payload) or not isinstance(row.created_at, datetime):
            continue
        case_id = str(case_id_of_key(row.correlation_key) or "")
        if not case_id:
            continue
        counts["cancelled"] += 1
        keys_of = by_case.setdefault(case_id, {})
        key = str(row.correlation_key)
        if key not in keys_of or row.created_at > keys_of[key]:
            keys_of[key] = row.created_at
    for case_id, keys in by_case.items():
        try:
            case = await db.get(CtemCase, uuid.UUID(case_id))
        except ValueError:
            continue
        if case is None or case.state not in OPEN_STATES:
            continue
        newest = {
            str(key): created
            for key, created in (
                await db.execute(
                    select(WorkItem.correlation_key, func.max(WorkItem.created_at))
                    .where(WorkItem.correlation_key.in_(list(keys)))
                    .group_by(WorkItem.correlation_key)
                )
            ).all()
        }
        stranded = stranded_keys(keys, newest)
        if not stranded:
            continue
        counts["stranded"] += 1
        history = (await case_history.events_of(db, [case.id])).get(case.id, [])
        if loop_requests.request_loop(db, pending, case, actor=SYSTEM_ACTOR, reason=STRANDED_REASON, history=history, now=at):
            counts["requested"] += 1
    return counts


async def _upgrade_done() -> bool | None:
    """Whether the boot repair already ran for this version; ``None`` when Redis cannot say."""
    try:
        from app.core.redis import redis_client

        client: Any = await redis_client()
        return bool(await client.exists(UPGRADE_MARKER_KEY))
    except Exception as exc:
        logger.warning("CTEM executor refile repair: marker not read (%s)", format_exception_message(exc))
        return None


async def _mark_upgrade_done() -> None:
    try:
        from app.core.redis import redis_client

        client: Any = await redis_client()
        await client.set(UPGRADE_MARKER_KEY, datetime.now(UTC).isoformat())
    except Exception as exc:
        logger.warning("CTEM executor refile repair: marker not written (%s)", format_exception_message(exc))


async def run_upgrade_repair() -> dict[str, int]:
    """#4435: :func:`repair_stranded_refiles` once per :data:`UPGRADE_REPAIR_VERSION`, at boot.

    One replica at a time (a session advisory lock); the marker is written after a full pass and the
    loop events are raised after the commit. Never raises; answers the counts.
    """
    from app.core.database import async_session
    from app.services.ctem.cases import case_publish

    totals: dict[str, int] = {}
    try:
        if await _upgrade_done():
            return totals
        async with async_session() as lock_db:
            taken = await lock_db.scalar(
                text("SELECT pg_try_advisory_lock(hashtext(:key))"), {"key": _UPGRADE_LOCK_KEY}
            )
            if not taken:
                return totals
            try:
                async with async_session() as db:
                    out = await repair_stranded_refiles(db)
                    await db.commit()
                await case_publish.publish_pending(out.pop("pending"))
                totals = {name: int(value) for name, value in out.items()}
                await _mark_upgrade_done()
            finally:
                await lock_db.execute(text("SELECT pg_advisory_unlock(hashtext(:key))"), {"key": _UPGRADE_LOCK_KEY})
        logger.info("CTEM #4435 executor refile repair at upgrade: %s", totals)
    except Exception as exc:
        logger.error("CTEM executor refile repair at upgrade not run: %s", format_exception_message(exc))
    return totals


__all__ = [
    "STRANDED_REASON",
    "UPGRADE_REPAIR_VERSION",
    "repair_stranded_refiles",
    "run_upgrade_repair",
    "stranded_keys",
]
