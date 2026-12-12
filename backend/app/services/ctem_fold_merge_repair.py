# SPDX-License-Identifier: Apache-2.0

"""#5112: repair, once at upgrade, the cases the #5088 container fold merged as duplicates.

Before #5112 ``pir_desk_case_fold._fold_container_case`` merged a case keyed on an OpenCTI
container into the case of the threat it holds with the #4379 duplicate merge: the survivor kept
its own state (``new`` when the fold opened it), the merged case's validations were dropped, and
its open decisions, detection-gap items and loop item were cancelled with
``ctem_cases_store.MERGED_ITEM_RESULT``.

For every ``merge`` event whose reason ends ``(#5088)`` and whose survivor is still open, this
repair:

* reopens the items that merge cancelled, re-pointed to the survivor (key and payload case link),
  unless the survivor already holds an open item with that key;
* lifts the survivor to the newest open state the history recorded before the merge, when it is
  further along than its current one;
* restores the validations the merged history recorded and the survivor lacks;
* ends a gate the survivor waits on with no open decision left (``end_orphan_waits``);
* asks the Loop to run on the survivor.

Idempotent: a reopened item is no longer cancelled, a state already reached is not written again,
a validation already held is not added. A Redis marker skips it on the next boots, one replica at
a time (an advisory lock), run from ``ctem_upgrade_repairs``.
"""

from __future__ import annotations

import logging
import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.utils import format_exception_message

logger = logging.getLogger(__name__)

#: The repair the boot pass last ran; a new rule bumps it so the next boot runs again.
UPGRADE_REPAIR_VERSION = "5112"
#: The Redis key that records the boot repair ran for :data:`UPGRADE_REPAIR_VERSION`.
UPGRADE_MARKER_KEY = f"ctem:fold-merge-repair:{UPGRADE_REPAIR_VERSION}"
_UPGRADE_LOCK_KEY = "ctem-fold-merge-repair"
#: The tail of the reason a #5088 container fold wrote on its ``merge`` event.
FOLD_REASON_TAIL = "(#5088)"
#: The note written on top of an item this repair reopened.
REOPEN_NOTE = (
    "reopened on CTEM case {survivor_id}: the #5088 fold merged case {case_id} into it and cancelled this (#5112)"
)


def restored_validations(events: list[Any], before: datetime) -> list[dict[str, Any]]:
    """The validation entries the ``validation`` events before *before* record, oldest first (pure).

    Each event carries ``to_value`` (the result) and ``evidence`` ``<provider>:<ref>``.
    """
    out: list[dict[str, Any]] = []
    for event in sorted(events, key=lambda e: _utc(getattr(e, "at", None))):
        if getattr(event, "kind", None) != "validation" or _utc(getattr(event, "at", None)) > before:
            continue
        provider, _, ref = str(getattr(event, "evidence", None) or "").partition(":")
        result = getattr(event, "to_value", None)
        if not provider or not ref or not result:
            continue
        out.append(
            {
                "provider": provider[:40],
                "kind": "validation",
                "ref": ref[:300],
                "result": str(result),
                "at": _utc(getattr(event, "at", None)).isoformat(),
                "restored_by": "#5112",
            }
        )
    return out


def state_before(events: list[Any], before: datetime) -> str | None:
    """The newest open state a ``state`` event before *before* moved to, else ``None`` (pure)."""
    from app.models.ctem_case import OPEN_STATES

    rows = [
        e
        for e in events
        if getattr(e, "kind", None) == "state"
        and _utc(getattr(e, "at", None)) <= before
        and getattr(e, "to_value", None) in OPEN_STATES
    ]
    if not rows:
        return None
    newest = max(rows, key=lambda e: _utc(getattr(e, "at", None)))
    return str(newest.to_value)


def _utc(value: datetime | None) -> datetime:
    if value is None:
        return datetime.min.replace(tzinfo=UTC)
    return value if value.tzinfo else value.replace(tzinfo=UTC)


async def repair_fold_merges(db: AsyncSession, *, now: datetime | None = None, pending: Any = None) -> dict[str, int]:
    """Repair every survivor of a #5088 fold merge (module docstring); the counts. The caller commits."""
    from app.models.ctem_case import OPEN_STATES, CtemCase, CtemCaseEvent
    from app.models.work_item import WORK_ITEM_TERMINAL_STATUSES, WorkItem
    from app.services import ctem_case_loop as loop
    from app.services import ctem_cases_store as store
    from app.services.work_item_case_decision_fold import prepend_note

    now = now or datetime.now(UTC)
    out = {"cases": 0, "items_reopened": 0, "states_restored": 0, "validations_restored": 0}
    merges = (
        (
            await db.execute(
                select(CtemCaseEvent).where(
                    CtemCaseEvent.kind == "merge", CtemCaseEvent.reason.like(f"%{FOLD_REASON_TAIL}")
                )
            )
        )
        .scalars()
        .all()
    )
    for merge in merges:
        try:
            source_id = uuid.UUID(str(merge.from_value))
        except (TypeError, ValueError):
            continue
        survivor = await db.get(CtemCase, merge.case_id)
        if survivor is None or survivor.state not in OPEN_STATES or getattr(survivor, "demo", False):
            continue
        merged_at = _utc(merge.at)
        old, new = str(source_id), str(survivor.id)
        changed = False
        result = store.MERGED_ITEM_RESULT.format(case_id=source_id, survivor_id=survivor.id)
        cancelled = (
            (await db.execute(select(WorkItem).where(WorkItem.status == "cancelled", WorkItem.result == result)))
            .scalars()
            .all()
        )
        for item in cancelled:
            key = item.correlation_key.replace(old, new) if isinstance(item.correlation_key, str) else None
            if key:
                taken = await db.scalar(
                    select(WorkItem.id).where(
                        WorkItem.correlation_key == key,
                        WorkItem.status.notin_(WORK_ITEM_TERMINAL_STATUSES),
                        WorkItem.id != item.id,
                    )
                )
                if taken is not None:
                    continue
                item.correlation_key = key
            payload = dict(item.payload or {})
            for field in ("ctem_case_id", "case_id"):
                if str(payload.get(field) or "") == old:
                    payload[field] = new
            item.payload = payload
            item.status = "blocked" if item.needs_human or item.ask else "open"
            item.needs_human = bool(item.ask)
            item.result = None
            item.completed_at = None
            item.not_before = now
            item.last_activity_at = now
            prepend_note(item, REOPEN_NOTE.format(survivor_id=survivor.id, case_id=source_id), now)
            out["items_reopened"] += 1
            changed = True
        history = (await db.execute(select(CtemCaseEvent).where(CtemCaseEvent.case_id == survivor.id))).scalars().all()
        # Compared on (provider, ref, result): the entries the survivor holds carry their own times.
        held = {
            (v.get("provider"), v.get("ref"), v.get("result"))
            for v in survivor.validations or []
            if isinstance(v, dict)
        }
        fresh = [
            v
            for v in restored_validations(list(history), merged_at)
            if (v["provider"], v["ref"], v["result"]) not in held
        ]
        if fresh:
            survivor.validations = [*(survivor.validations or []), *fresh]
            out["validations_restored"] += len(fresh)
            changed = True
        target_state = state_before(list(history), merged_at)
        if target_state and store.further_state(target_state, survivor.state):
            db.add(
                loop._event(
                    survivor.id,
                    "system",
                    "state",
                    now,
                    from_value=survivor.state,
                    to_value=target_state,
                    reason=f"restored after the #5088 fold merged case {source_id} into this one (#5112)",
                )
            )
            survivor.state = target_state
            survivor.state_since = now
            out["states_restored"] += 1
            changed = True
        await db.flush()
        if await store.end_orphan_waits(db, survivor, now=now):
            changed = True
        if changed:
            out["cases"] += 1
            reason = REOPEN_NOTE.format(survivor_id=survivor.id, case_id=source_id)
            loop.request_loop(db, pending, survivor, actor="system", reason=reason, history=list(history), now=now)
    return out


async def _upgrade_done() -> bool | None:
    try:
        from app.core.redis import redis_client

        client: Any = await redis_client()
        return bool(await client.exists(UPGRADE_MARKER_KEY))
    except Exception as exc:
        logger.warning("CTEM fold merge repair: marker not read (%s)", format_exception_message(exc))
        return None


async def _mark_upgrade_done() -> None:
    try:
        from app.core.redis import redis_client

        client: Any = await redis_client()
        await client.set(UPGRADE_MARKER_KEY, datetime.now(UTC).isoformat())
    except Exception as exc:
        logger.warning("CTEM fold merge repair: marker not written (%s)", format_exception_message(exc))


async def run_upgrade_repair() -> dict[str, int]:
    """#5112: :func:`repair_fold_merges` once per repair version, one replica at a time. Never raises."""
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
                pending = loop.PendingEvents()
                async with async_session() as db:
                    totals = await repair_fold_merges(db, pending=pending)
                    await db.commit()
                await loop.publish_pending(pending)
                await _mark_upgrade_done()
            finally:
                await lock_db.execute(text("SELECT pg_advisory_unlock(hashtext(:key))"), {"key": _UPGRADE_LOCK_KEY})
        logger.info("CTEM #5112 fold merge repair at upgrade: %s", totals)
    except Exception as exc:
        logger.error("CTEM fold merge repair at upgrade not run: %s", format_exception_message(exc))
    return totals


__all__ = [
    "FOLD_REASON_TAIL",
    "REOPEN_NOTE",
    "UPGRADE_REPAIR_VERSION",
    "repair_fold_merges",
    "restored_validations",
    "run_upgrade_repair",
    "state_before",
]
