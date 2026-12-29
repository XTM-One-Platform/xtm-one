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
it a refusal is not kept and its caller is told to retry, as before. :func:`~app.services.ctem.cases.refused_replay.replay`
records every kept signal through ``signal_record.record_signal`` and the scope gate
(``signal_admission.evaluate_after_record``), so the case opens or joins as for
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

import json
import logging
import uuid
from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import Any

from app.services.ctem.core import redis_connection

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
        client = await redis_connection.connect()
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
        client = await redis_connection.connect()
        return int(await client.hlen(key))
    except Exception:
        return 0


def _input(raw: dict[str, Any]) -> Any:
    from app.services.ctem.signals import signals as ctem_signals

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






async def _progress(progress: Callable[[int, int], Awaitable[None]], done: int, total: int) -> None:
    try:
        await progress(done, total)
    except Exception:
        logger.info("CTEM refused signals: a progress report failed (the replay goes on)", exc_info=True)
