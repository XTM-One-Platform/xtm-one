# SPDX-License-Identifier: Apache-2.0

"""The signals refused while intake was paused, kept and recorded once it reopens (#2821).

A purge of every signal pauses intake for its delete step (``ctem_signal_purge``,
#2528, #2820). Until #2821 a signal refused in that window was lost unless its
caller retried: a source that pushes once, or an agent whose retry item no inbox
took, left the exposure out of every case.

Now :func:`keep` stores each refused signal, already normalized, in one Redis hash
(:data:`KEY`), one field per organization, recorder and dedupe key: the same
change refused twice is kept once, its latest sighting winning (the recording
merges evidence as it always does). The hash is bounded (:data:`MAX_KEPT`): past
it a refusal is not kept and its caller is told to retry, as before. :func:`replay`
records every kept signal through ``ctem_signals.record_signal`` and the scope gate
(``ctem_scope_gate_store.evaluate_after_record``), so the case opens or joins as for
a live delivery. The purge job replays right after the delete step lifts the pause;
the CTEM background passes replay too (``ctem_background_passes``), so a pause a
lost pod left to its TTL is drained as well. A kept signal a replay refuses for a
reason other than the pause (a ``ctem_signals.SignalError``: a source switched off
meanwhile, a field now invalid) or a malformed kept entry is dropped and logged; any
other failure (a database or lock error, a failure of the scope gate or the publish,
#2849) keeps it, counted ``left``, for the next replay, the TTL still bounding it; a
pause back mid-replay stops it with the rest kept.

A replay never blocks its caller (#2959): each recording has a deadline
(:data:`ENTRY_TIMEOUT_SECONDS`), one that hangs is cut and kept, counted ``left``; a
caller can bound the whole replay (``budget``), what is not reached then stays kept for
the background pass, and can follow it (``progress``, called with done and total).
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import Any

logger = logging.getLogger(__name__)

#: The Redis hash of the refused signals, one field per organization, recorder and dedupe key.
KEY = "ctem:signals:refused"
#: The Redis hash of the manual and agent-recorded signals a purge snapshots before its delete (#2880):
#: no route re-reads them, so they are recorded again through the same intake once the delete is over.
MANUAL_KEY = "ctem:signals:purge-manual"
#: At most this many refused signals are kept; past it a refusal is not kept and its caller retries.
MAX_KEPT = 5000
#: How long the kept signals live without a replay (a lost store never keeps them for good).
TTL_SECONDS = 7 * 24 * 3600
#: How long one kept signal's recording may take before it is cut and kept for the next replay (#2959).
ENTRY_TIMEOUT_SECONDS = 30.0


async def _redis() -> Any:
    from app.services import ctem_signal_purge as purge

    return await purge._redis()


def _field(organization_id: uuid.UUID, recorded_by: str, dedupe_key: str) -> str:
    return f"{organization_id}:{recorded_by}:{dedupe_key}"


def _entry(
    organization_id: uuid.UUID,
    signal: Any,
    recorded_via: str,
    recorded_by: str,
    recorded_by_agent_id: str | None = None,
    recorded_by_run_id: str | None = None,
) -> str:
    observed = signal.observed_at.isoformat() if signal.observed_at else None
    return json.dumps(
        {
            "organization_id": str(organization_id),
            "recorded_via": recorded_via,
            "recorded_by": recorded_by,
            # #2971: the agent and the run that recorded it, replayed with it.
            "recorded_by_agent_id": recorded_by_agent_id,
            "recorded_by_run_id": recorded_by_run_id,
            "signal": {
                "trigger_path": signal.trigger_path,
                "source_provider": signal.source_provider,
                "subject_kind": signal.subject_kind,
                "subject_ref": signal.subject_ref,
                "lens": signal.lens,
                "source_external_id": signal.source_external_id,
                "subject_label": signal.subject_label,
                "observed_at": observed,
                "evidence": signal.evidence,
                "dedupe_key": signal.dedupe_key,
                # A stored row the purge keeps has no such flag: its devices are not its source's whole list.
                "whole_device_list": getattr(signal, "whole_device_list", False),
                "joins_sources": getattr(signal, "joins_sources", False),
            },
        },
        default=str,
    )


async def keep(
    organization_id: uuid.UUID,
    signal: Any,
    *,
    recorded_via: str,
    recorded_by: str,
    key: str = KEY,
    recorded_by_agent_id: str | None = None,
    recorded_by_run_id: str | None = None,
) -> bool:
    """Keep one refused, normalized *signal* for the replay; False when it could not be kept (full, store down).

    *key* is the hash it goes to: :data:`KEY` (refused during a pause) or :data:`MANUAL_KEY` (a purge's snapshot, #2880).
    """
    field = _field(organization_id, recorded_by, signal.dedupe_key or "")
    try:
        client = await _redis()
        if not await client.hexists(key, field) and int(await client.hlen(key)) >= MAX_KEPT:
            logger.warning("CTEM refused signals: %d already kept in %s, this one is not kept", MAX_KEPT, key)
            return False
        await client.hset(
            key,
            field,
            _entry(organization_id, signal, recorded_via, recorded_by, recorded_by_agent_id, recorded_by_run_id),
        )
        await client.expire(key, TTL_SECONDS)
        return True
    except Exception:
        logger.warning("CTEM refused signals: a refused signal could not be kept", exc_info=True)
        return False


async def kept_count(key: str = KEY) -> int:
    """How many refused signals wait for a replay; 0 when the store cannot be read."""
    try:
        client = await _redis()
        return int(await client.hlen(key))
    except Exception:
        return 0


def _input(raw: dict[str, Any]) -> Any:
    from app.services import ctem_signals

    observed = raw.get("observed_at")
    evidence = raw.get("evidence")
    return ctem_signals.SignalInput(
        trigger_path=str(raw.get("trigger_path") or ""),
        source_provider=str(raw.get("source_provider") or ""),
        subject_kind=str(raw.get("subject_kind") or ""),
        subject_ref=str(raw.get("subject_ref") or ""),
        lens=str(raw.get("lens") or ""),
        source_external_id=raw.get("source_external_id") or None,
        subject_label=raw.get("subject_label") or None,
        observed_at=datetime.fromisoformat(observed) if observed else None,
        evidence=evidence if isinstance(evidence, dict) else {},
        dedupe_key=raw.get("dedupe_key") or None,
        whole_device_list=raw.get("whole_device_list") is True,
        joins_sources=raw.get("joins_sources") is True,
    )


async def _record_one(sessions: Any, entry: dict[str, Any]) -> None:
    from app.services import ctem_case_loop, ctem_scope_gate_store, ctem_signals
    from app.services.ctem_loop_stream import publish_signal_update

    async with sessions() as db:
        row, created = await ctem_signals.record_signal(
            db,
            organization_id=uuid.UUID(str(entry["organization_id"])),
            signal=_input(entry.get("signal") or {}),
            recorded_via=str(entry.get("recorded_via") or ""),
            recorded_by=str(entry.get("recorded_by") or ""),
            recorded_by_agent_id=entry.get("recorded_by_agent_id") or None,
            recorded_by_run_id=entry.get("recorded_by_run_id") or None,
        )
        pending = await ctem_scope_gate_store.evaluate_after_record(db, row, created=created)
        await db.commit()
        await ctem_case_loop.publish_pending(pending)
        await publish_signal_update(db, row)


async def replay(
    sessions: Any = None,
    *,
    key: str = KEY,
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
    from app.services import ctem_signal_purge as purge
    from app.services import ctem_signals

    counts = {"recorded": 0, "dropped": 0, "left": 0}
    if sessions is None:
        from app.core.database import async_session as sessions
    try:
        if await purge.intake_paused():
            counts["left"] = await kept_count(key)
            return counts
        client = await _redis()
        kept = await client.hgetall(key)
    except Exception:
        logger.warning("CTEM refused signals: the kept signals could not be read", exc_info=True)
        return counts
    fields = list(kept or {})
    timeout = ENTRY_TIMEOUT_SECONDS if entry_timeout is None else entry_timeout
    started = time.monotonic()
    for index, field in enumerate(fields):
        if index and progress is not None:
            await _progress(progress, index, len(fields))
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
        await _progress(progress, len(fields), len(fields))
    if counts["recorded"] or counts["dropped"]:
        logger.info("CTEM refused signals replayed: %s", counts)
    return counts


async def _progress(progress: Callable[[int, int], Awaitable[None]], done: int, total: int) -> None:
    try:
        await progress(done, total)
    except Exception:
        logger.info("CTEM refused signals: a progress report failed (the replay goes on)", exc_info=True)
