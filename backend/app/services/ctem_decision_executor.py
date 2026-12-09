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
refile request (:data:`REFILE_MARKER` in its ``loop_requested`` row) is the refiled card: it is
never flagged, so the daily pass writes nothing new once the loop refiled the case.

The loop's cancel of a flagged decision is the platform's ask, never a person's cancel (#4435):
``ctem_case_loop.held_decision`` and the stall sweep leave it out, so the replacement is filed.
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
from sqlalchemy.exc import SQLAlchemyError

from app.core.utils import format_exception_message

logger = logging.getLogger(__name__)

#: The payload key set on a decision filed for the OpenAEV agent while OpenAEV uses another executor.
FLAG_KEY = "agent_not_in_use"
#: The executors OpenAEV uses, recorded beside the flag.
EXECUTORS_KEY = "executors_in_use"

NOTE = (
    "OpenAEV runs injects on endpoints through {executors}, not through its own agent: an option to install "
    "or reinstall the OpenAEV agent does not apply. Cancel this decision with a note naming its replacement and "
    "file it again with executor options: restore the EDR sensor of the device, confirm the device retired, "
    "or accept the gap (#4391)."
)
#: The end of the ``loop_requested`` reason the re-scope writes when it asks the loop to refile (#4391).
REFILE_MARKER = "to refile with executor options (#4391)"
#: The repair version the boot run last ran for; a new rule bumps it so the next boot runs again.
UPGRADE_REPAIR_VERSION = "4435"
#: The Redis key that records the boot repair ran for :data:`UPGRADE_REPAIR_VERSION`.
UPGRADE_MARKER_KEY = f"ctem:executor-refile-repair:{UPGRADE_REPAIR_VERSION}"
_UPGRADE_LOCK_KEY = "ctem-executor-refile-repair"
#: The ``loop_requested`` reason of the stranded-case repair; ends with :data:`REFILE_MARKER`.
STRANDED_REASON = "a flagged decision was cancelled before its replacement could be filed (#4435) " + REFILE_MARKER


def refile_reason(executors: str, count: int) -> str:
    """The ``loop_requested`` reason of a refile request; ends with :data:`REFILE_MARKER`."""
    return (
        f"OpenAEV runs endpoints through {executors}, not its agent: {count} agent-based decision(s) " + REFILE_MARKER
    )


def newest_refile_request(history: list[Any]) -> datetime | None:
    """When the newest refile request of a case history was written (:data:`REFILE_MARKER`), else None. Pure."""
    newest: datetime | None = None
    for event in history:
        at = getattr(event, "at", None)
        if getattr(event, "kind", None) != "loop_requested" or not isinstance(at, datetime):
            continue
        if REFILE_MARKER not in str(getattr(event, "reason", None) or ""):
            continue
        if newest is None or at > newest:
            newest = at
    return newest


async def _refiled_at(db: Any, case: Any) -> datetime | None:
    from app.services import ctem_cases_store as store

    try:
        history = (await store.events_of(db, [case.id])).get(case.id, [])
    except SQLAlchemyError:
        logger.warning("CTEM case %s: history unreadable; refile time unknown", case.id, exc_info=True)
        return None
    return newest_refile_request(history)


async def flag_agent_decisions(db: Any, case: Any, *, executors: tuple[str, ...], now: datetime) -> list[Any]:
    """Note and flag every open decision of *case* not yet flagged; answers the decisions flagged now.

    A decision created after the case's newest refile request is the card the loop filed again
    with executor options: it is skipped, so a kept case is not flagged and refiled every pass.
    """
    from app.services.ctem_decision_retarget import _case_id, open_decisions
    from app.services.work_item import stamped_note

    case_id = str(case.id)
    try:
        found = await open_decisions(db, case_id)
    except SQLAlchemyError:
        logger.warning("CTEM case %s: open decisions unreadable; none flagged for the executor", case_id, exc_info=True)
        return []
    refiled_at = await _refiled_at(db, case) if found else None
    names = ", ".join(executors) or "another executor"
    flagged: list[Any] = []
    for item in found:
        if str(_case_id(getattr(item, "correlation_key", None)) or "") != case_id:
            continue
        payload = dict(getattr(item, "payload", None) or {})
        if payload.get(FLAG_KEY):
            continue
        created = getattr(item, "created_at", None)
        if refiled_at is not None and isinstance(created, datetime) and created >= refiled_at:
            continue  # filed again by the loop after the refile request: never flagged again
        item.payload = {**payload, FLAG_KEY: True, EXECUTORS_KEY: list(executors)}
        note = stamped_note(NOTE.format(executors=names), now)
        item.description = f"{note}\n\n{item.description}" if item.description else note
        item.last_activity_at = now
        flagged.append(item)
    return flagged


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

    A cancelled ``ctem:<x>:<case>`` item carrying :data:`FLAG_KEY` and no platform-cancel marker,
    on an open case, that is still the newest item of its key (no refiled card after it, open or
    answered), strands its case. The loop request goes
    through ``ctem_case_loop.request_loop`` (one per window). Answers the counts and the pending
    events to raise after the caller's commit.
    """
    from app.models.ctem_case import OPEN_STATES, CtemCase
    from app.models.work_item import WorkItem
    from app.services import ctem_case_loop as loop
    from app.services import ctem_cases as rules
    from app.services import ctem_cases_store as store
    from app.services.ctem_decision_retarget import _case_id
    from app.services.work_item_case_decision_fold import is_platform_cancel

    at = now or datetime.now(UTC)
    pending = loop.PendingEvents()
    counts: dict[str, Any] = {"cancelled": 0, "stranded": 0, "requested": 0, "pending": pending}
    rows = (
        (
            await db.execute(
                select(WorkItem).where(
                    WorkItem.status == "cancelled",
                    WorkItem.correlation_key.like("ctem:%"),
                    WorkItem.payload[FLAG_KEY].as_string().is_not(None),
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
        case_id = str(_case_id(row.correlation_key) or "")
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
        history = (await store.events_of(db, [case.id])).get(case.id, [])
        if loop.request_loop(
            db, pending, case, actor=rules.SYSTEM_ACTOR, reason=STRANDED_REASON, history=history, now=at
        ):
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
    from app.services import ctem_case_loop as loop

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
                await loop.publish_pending(out.pop("pending"))
                totals = {name: int(value) for name, value in out.items()}
                await _mark_upgrade_done()
            finally:
                await lock_db.execute(text("SELECT pg_advisory_unlock(hashtext(:key))"), {"key": _UPGRADE_LOCK_KEY})
        logger.info("CTEM #4435 executor refile repair at upgrade: %s", totals)
    except Exception as exc:
        logger.error("CTEM executor refile repair at upgrade not run: %s", format_exception_message(exc))
    return totals


__all__ = [
    "EXECUTORS_KEY",
    "FLAG_KEY",
    "NOTE",
    "REFILE_MARKER",
    "STRANDED_REASON",
    "UPGRADE_REPAIR_VERSION",
    "flag_agent_decisions",
    "newest_refile_request",
    "refile_reason",
    "repair_stranded_refiles",
    "run_upgrade_repair",
    "stranded_keys",
]
