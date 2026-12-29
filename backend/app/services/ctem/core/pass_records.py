# SPDX-License-Identifier: Apache-2.0

"""The last run and the past runs of each CTEM pass, as Redis keeps them (#3059, #4236)."""

from __future__ import annotations

import json
import time
from datetime import datetime
from typing import Any

from app.services.ctem.core import redis_connection

#: The end states; ``running`` while it works, ``interrupted`` when read after its process died.
RUNNING = "running"
COMPLETED = "completed"
SKIPPED = "skipped"
FAILED = "failed"
INTERRUPTED = "interrupted"
#: #4293 reopen: a pass that stopped itself at its limit, what it committed kept (its outcome says ``stopped``).
PARTIAL = "partial"
INTERRUPTED_NOTE = "cut by a restart: its process ended mid-pass, rolled back to the last committed batch"
RECORD_KEY = "ctem:pass-run:{name}"
ALIVE_KEY = "ctem:pass-run:{name}:alive"
HISTORY_KEY = "ctem:pass-run:{name}:history"
#: How long a record is kept (the outcomes' own window).
KEEP_SECONDS = 30 * 24 * 3600
#: How many finished runs the history of one pass keeps.
HISTORY_MAX = 500


async def read(name: str) -> dict[str, Any] | None:
    """Pass *name*'s last run as kept, a ``running`` one without heartbeat read ``interrupted``; ``None`` if none."""
    try:
        client = await redis_connection.connect()
        raw = await client.get(RECORD_KEY.format(name=name))
        record = json.loads(raw) if raw else None
        if not isinstance(record, dict):
            return None
        if record.get("state") == RUNNING and not await client.get(ALIVE_KEY.format(name=name)):
            record = {**record, "state": INTERRUPTED, "note": INTERRUPTED_NOTE}
    except Exception:
        return None
    return record


async def history(
    name: str,
    since: datetime | None = None,
    until: datetime | None = None,
    limit: int = 50,
) -> tuple[list[dict[str, Any]], bool]:
    """Pass *name*'s finished runs started in [*since*, *until*], newest first, at most *limit*.

    Answers the runs and whether the window holds more than *limit*; ``([], False)`` without Redis.
    """
    floor = time.time() - KEEP_SECONDS
    low = max(floor, since.timestamp()) if since else floor
    high: float | str = until.timestamp() if until else "+inf"
    limit = max(1, int(limit))
    try:
        raw = await (await redis_connection.connect()).zrevrangebyscore(
            HISTORY_KEY.format(name=name), high, low, start=0, num=limit + 1
        )
    except Exception:
        return [], False
    runs: list[dict[str, Any]] = []
    for item in raw or ():
        try:
            run = json.loads(item)
        except (TypeError, ValueError):
            continue
        if isinstance(run, dict):
            runs.append(run)
    return runs[:limit], len(runs) > limit
