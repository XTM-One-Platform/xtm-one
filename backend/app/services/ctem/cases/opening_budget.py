# SPDX-License-Identifier: Apache-2.0

"""How many cases may open a minute."""

from __future__ import annotations

import time
from typing import Any

#: Most new cases one vertical opens per minute when ``CTEM_CASE_OPEN_PER_MINUTE`` is not set (#2570).
OPEN_PER_MINUTE_DEFAULT = 10


#: The Redis key prefix of the per-minute opening budget of a vertical (#2570).
_BUDGET_KEY = "ctem:cases:open-budget:"


#: The process-local budget used when Redis is unreachable: never fail open during a storm.
_LOCAL_BUDGET: dict[str, int] = {}


def open_per_minute() -> int:
    """``CTEM_CASE_OPEN_PER_MINUTE`` (0 or less: no limit), else :data:`OPEN_PER_MINUTE_DEFAULT`."""
    import os

    try:
        return int(os.environ.get("CTEM_CASE_OPEN_PER_MINUTE") or OPEN_PER_MINUTE_DEFAULT)
    except ValueError:
        return OPEN_PER_MINUTE_DEFAULT


def _budget_key(vertical: str, now: float | None = None) -> str:
    minute = int((time.time() if now is None else now) // 60)
    return f"{_BUDGET_KEY}{vertical}:{minute}"


async def redis() -> Any:
    from app.core.redis import redis_client

    return await redis_client()


async def opened_this_minute(vertical: str) -> int:
    """How many new cases *vertical* opened in the current minute (the budget read, nothing taken)."""
    key = _budget_key(vertical)
    try:
        client = await redis()
        return int(await client.get(key) or 0)
    except Exception:
        return _LOCAL_BUDGET.get(key, 0)


async def budget_left(vertical: str) -> int | None:
    """The new cases *vertical* may still open this minute; None when opening is not rate-limited."""
    limit = open_per_minute()
    if limit <= 0:
        return None
    return max(0, limit - await opened_this_minute(vertical))


async def take_opening_token(vertical: str) -> bool:
    """Take one new case of the per-minute budget of *vertical* (#2570); False when it is spent.

    Every automatic opening path (scope gate confirmation, source read, sweep, drain, paced pass)
    goes through ``case_open.open_from_signal``, which takes a token before it creates a
    case: a storm of confirmed signals opens at most the budget per minute, each case keeping its
    own supervising run, and the rest stays ``confirmed`` and opens on the next passes. A signal
    that joins an open case takes no token. Redis unreachable: a process-local budget, never none.
    """
    limit = open_per_minute()
    if limit <= 0:
        return True
    key = _budget_key(vertical)
    try:
        client = await redis()
        used = int(await client.incr(key))
        if used == 1:
            await client.expire(key, 120)
    except Exception:
        for stale in [k for k in _LOCAL_BUDGET if k.startswith(f"{_BUDGET_KEY}{vertical}:") and k != key]:
            _LOCAL_BUDGET.pop(stale, None)
        used = _LOCAL_BUDGET[key] = _LOCAL_BUDGET.get(key, 0) + 1
    return used <= limit
