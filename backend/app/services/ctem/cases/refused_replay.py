# SPDX-License-Identifier: Apache-2.0

"""Replaying the signals refused at intake."""

from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from collections.abc import Awaitable, Callable
from typing import Any

from app.services.ctem.core import redis_connection
from app.services.ctem.signals import signal_refused as ctem_signal_refused

logger = logging.getLogger(__name__)


async def _record_one(sessions: Any, entry: dict[str, Any]) -> None:
    from app.services.ctem.cases import case_publish, signal_admission, signal_record
    from app.services.ctem.core.loop_stream import publish_signal_update

    async with sessions() as db:
        row, created = await signal_record.record_signal(
            db,
            organization_id=uuid.UUID(str(entry["organization_id"])),
            signal=ctem_signal_refused._input(entry.get("signal") or {}),
            recorded_via=str(entry.get("recorded_via") or ""),
            recorded_by=str(entry.get("recorded_by") or ""),
            recorded_by_agent_id=entry.get("recorded_by_agent_id") or None,
            recorded_by_run_id=entry.get("recorded_by_run_id") or None,
        )
        pending = await signal_admission.evaluate_after_record(db, row, created=created)
        await db.commit()
        await case_publish.publish_pending(pending)
        await publish_signal_update(db, row)


async def replay(
    sessions: Any = None,
    *,
    key: str = ctem_signal_refused.KEY,
    progress: Callable[[int, int], Awaitable[None]] | None = None,
    budget: float | None = None,
    entry_timeout: float | None = None,
) -> dict[str, int]:
    """Record every kept signal of *key* now intake is open; ``{recorded, dropped, left}``. Never raises.

    ``dropped``: refused for good (a ``SignalError`` other than the pause, a malformed
    entry), removed. ``left``: kept for the next replay (a pause back, a transient failure,
    a recording past *entry_timeout* seconds (:data:`ENTRY_TIMEOUT_SECONDS` by default), or
    every entry not reached within *budget* seconds, #2959). *progress* is awaited after each
    entry with the entries handled and the total; a failure of it never stops the replay.
    """
    from app.services.ctem.cases import intake_pause
    from app.services.ctem.signals import signals as ctem_signals

    counts = {"recorded": 0, "dropped": 0, "left": 0}
    if sessions is None:
        from app.core.database import async_session as sessions
    try:
        if await intake_pause.intake_paused():
            counts["left"] = await ctem_signal_refused.kept_count(key)
            return counts
        client = await redis_connection.connect()
        kept = await client.hgetall(key)
    except Exception:
        logger.warning("CTEM refused signals: the kept signals could not be read", exc_info=True)
        return counts
    fields = list(kept or {})
    timeout = ctem_signal_refused.ENTRY_TIMEOUT_SECONDS if entry_timeout is None else entry_timeout
    started = time.monotonic()
    for index, field in enumerate(fields):
        if index and progress is not None:
            await ctem_signal_refused._progress(progress, index, len(fields))
        if budget is not None and time.monotonic() - started >= budget:
            # Past the caller's budget (#2959): the rest stays kept, the background pass replays it.
            counts["left"] += len(fields) - index
            logger.info("CTEM refused signals: %d left for the background pass (budget spent)", len(fields) - index)
            return counts
        try:
            entry = json.loads(kept[field])
            await asyncio.wait_for(_record_one(sessions, entry), timeout=timeout)
            counts["recorded"] += 1
        except ctem_signals.SignalIntakePausedError:
            # Paused again (another purge): what is left stays kept for the next replay.
            counts["left"] += len(fields) - index
            return counts
        except TimeoutError:
            # A recording that hangs (#2959): cut, kept for the next replay, never blocking the caller.
            logger.warning("CTEM refused signals: kept signal %s cut after %ss, left", field, timeout)
            counts["left"] += 1
            continue
        except (ValueError, KeyError, TypeError):
            # A SignalError (a ValueError) or a malformed entry: refused for good, dropped.
            logger.warning("CTEM refused signals: kept signal %s dropped, its replay was refused", field, exc_info=True)
            counts["dropped"] += 1
        except Exception:
            # Transient (database, lock, scope gate, publish): kept for the next replay (#2849).
            logger.warning("CTEM refused signals: kept signal %s left for the next replay", field, exc_info=True)
            counts["left"] += 1
            continue
        try:
            await client.hdel(key, field)
        except Exception:
            logger.info(
                "CTEM refused signals: %s not removed after its replay (its dedupe key absorbs a repeat)", field
            )
    if fields and progress is not None:
        await ctem_signal_refused._progress(progress, len(fields), len(fields))
    if counts["recorded"] or counts["dropped"]:
        logger.info("CTEM refused signals replayed: %s", counts)
    return counts
