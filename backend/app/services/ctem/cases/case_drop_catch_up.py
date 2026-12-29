# SPDX-License-Identifier: Apache-2.0

"""Cases whose ``ctem_case.opened`` was dropped at the queue limit are asked again within minutes (#4021).

A re-raised case event past its assignment's queue limit is dropped on arrival
(``drop_newest``, #2570) and its source raises it again: for ``ctem_case.opened``
that source is :func:`app.services.ctem.cases.case_routing.catch_up`. Before #4021 the
only scheduled catch-up was the hourly case sweep, so a burst left most of its
cases unrun for up to an hour or more, and the drop was a bare counter nobody saw.

- **Arm.** A dropped ``ctem_case.opened`` arms one short catch-up for its owner
  (the ``owner_fleet`` the event carries): a Redis ``SET NX EX`` of
  :data:`SHORT_CATCH_UP_SECONDS` debounces it, so a burst arms one pass per owner
  and window, never one per dropped delivery.
- **Pass.** The CTEM background passes run :func:`run_due` every cycle: each
  owner whose short catch-up came due gets ``catch_up(only={owner})``, bounded by
  its queue headroom as every catch-up is (the pass never trims the queue itself).
  While cases remain unasked (left out for headroom, or past one batch) the owner
  is armed again for the next window; a case left out spends no ask (``MAX_ASKS``
  unchanged).
- **Surface.** Every drop of a re-raised event is counted per automation for the
  burst (:data:`BURST_SECONDS` after the last drop), with its owner and the cases
  still waiting after the last short pass: ``get_fleet_health`` answers it as the
  ``case_deliveries_dropped`` finding (:func:`dropped_bursts`).

Best effort throughout: without Redis nothing is armed or counted and the
hourly sweep stays the catch-up, as before.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Iterable, Mapping
from typing import Any

logger = logging.getLogger(__name__)

#: How soon a dropped case opening is asked again, and the debounce window of one owner.
SHORT_CATCH_UP_SECONDS = 180
#: How long a burst's drop count is kept after its last drop.
BURST_SECONDS = 3600
#: The owners whose short catch-up is armed, scored by the time it comes due.
DUE_KEY = "ctem:cases:drop-catch-up:due"
#: The per-owner debounce of the arm (``SET NX EX``).
ARMED_KEY_PREFIX = "ctem:cases:drop-catch-up:armed:"
#: The per-automation drop record of a burst (a hash: count, owner, event, first_at, last_at).
DROPS_KEY_PREFIX = "ctem:cases:drops:"
#: The per-owner count of cases still waiting after the last short pass.
WAITING_KEY_PREFIX = "ctem:cases:drop-catch-up:waiting:"
#: The case event whose drop arms the short catch-up (its source is the routing catch-up).
CASE_OPENED = "ctem_case.opened"
#: The payload key a case event names its owner under (``ctem_case_routing.OWNER_KEY``).
OWNER_KEY = "owner_fleet"


async def _redis() -> Any:
    from app.core.redis import redis_client

    return await redis_client()


def _text(value: Any) -> str:
    return value.decode() if isinstance(value, bytes) else str(value)


async def arm(owner: str, *, now: float | None = None) -> bool:
    """Arm one short catch-up for *owner*; False when one is already armed in this window."""
    if not owner:
        return False
    now = time.time() if now is None else now
    client = await _redis()
    if not await client.set(f"{ARMED_KEY_PREFIX}{owner}", "1", nx=True, ex=SHORT_CATCH_UP_SECONDS):
        return False
    await client.zadd(DUE_KEY, {owner: now + SHORT_CATCH_UP_SECONDS})
    return True


async def record_drop(assignment_id: object, name: str, payload: Mapping[str, Any]) -> bool:
    """Count one dropped delivery of re-raised event *name* on its automation; arm its owner's catch-up.

    Answers whether a short catch-up was armed. Never raises: a counter never
    blocks a delivery decision.
    """
    owner = payload.get(OWNER_KEY) if isinstance(payload, Mapping) else None
    owner = owner if isinstance(owner, str) else ""
    try:
        client = await _redis()
        key = f"{DROPS_KEY_PREFIX}{assignment_id}"
        stamp = str(int(time.time()))
        await client.hincrby(key, "count", 1)
        await client.hsetnx(key, "first_at", stamp)
        await client.hset(key, mapping={"last_at": stamp, "event": name, "owner": owner})
        await client.expire(key, BURST_SECONDS)
        if name == CASE_OPENED and owner:
            return await arm(owner)
    except Exception as exc:
        logger.debug("Could not record the queue-full drop of assignment %s: %r", assignment_id, exc)
    return False


async def due_owners(*, now: float | None = None) -> list[str]:
    """Take the owners whose short catch-up came due (each answered once)."""
    now = time.time() if now is None else now
    client = await _redis()
    owners = [_text(o) for o in await client.zrangebyscore(DUE_KEY, 0, now)]
    taken: list[str] = []
    for owner in owners:
        # Several replicas may read the same owner: the one whose removal counts runs it.
        if await client.zrem(DUE_KEY, owner):
            taken.append(owner)
    return taken


async def run_due(*, now: float | None = None) -> dict[str, int]:
    """Catch up every owner whose short catch-up came due; re-arm those with cases still waiting.

    Answers the cases raised per owner. Never raises.
    """
    from app.services.ctem.cases.case_routing import CATCH_UP_BATCH, catch_up

    try:
        owners = await due_owners(now=now)
    except Exception as exc:
        logger.debug("CTEM drop catch-up: the due owners are unreadable: %r", exc)
        return {}
    raised: dict[str, int] = {}
    for owner in owners:
        outcome: dict[str, int] = {}
        raised[owner] = await catch_up(only={owner}, outcome=outcome)
        planned, left = outcome.get("planned", 0), outcome.get("left", 0)
        # Cases left for headroom, or a full batch that may hide more: another short pass.
        waiting = left + (1 if planned >= CATCH_UP_BATCH else 0)
        try:
            client = await _redis()
            await client.set(f"{WAITING_KEY_PREFIX}{owner}", str(left), ex=BURST_SECONDS)
            if waiting:
                await client.delete(f"{ARMED_KEY_PREFIX}{owner}")
                await arm(owner, now=now)
        except Exception as exc:
            logger.debug("CTEM drop catch-up: owner %s not re-armed: %r", owner, exc)
    if any(raised.values()):
        logger.info("CTEM drop catch-up: cases asked again within minutes of a queue-full drop: %s", raised)
    return raised


async def dropped_bursts(assignment_ids: Iterable[object]) -> dict[str, dict[str, Any]]:
    """The drop record of each automation of *assignment_ids* with a burst in its window.

    ``{assignment id: {count, event, owner, waiting, first_at, last_at}}``; empty
    without Redis.
    """
    ids = [str(a) for a in assignment_ids]
    if not ids:
        return {}
    try:
        client = await _redis()
        out: dict[str, dict[str, Any]] = {}
        for aid in ids:
            raw = await client.hgetall(f"{DROPS_KEY_PREFIX}{aid}")
            if not raw:
                continue
            row = {_text(k): _text(v) for k, v in raw.items()}
            count = int(row.get("count") or 0)
            if count <= 0:
                continue
            owner = row.get("owner") or ""
            waiting = await client.get(f"{WAITING_KEY_PREFIX}{owner}") if owner else None
            out[aid] = {
                "count": count,
                "event": row.get("event") or "",
                "owner": owner,
                "waiting": int(_text(waiting)) if waiting is not None else None,
                "first_at": row.get("first_at"),
                "last_at": row.get("last_at"),
            }
        return out
    except Exception as exc:
        logger.debug("CTEM drop records unreadable: %r", exc)
        return {}
