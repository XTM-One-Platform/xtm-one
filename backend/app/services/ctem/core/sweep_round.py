# SPDX-License-Identifier: Apache-2.0

"""How a step of the case sweep says it was cut at its deadline, and where it goes on (#6914).

A pass bounded by the sweep's deadline takes a :class:`PassRun`: it starts after ``run.after``, keeps there the last
case it read, and sets ``run.cut`` when it stops with cases left. The sweep never reads the clock to guess it: a pass
that ends its list just past the deadline is not cut.

A step whose passes read a long list of cases runs as a round (:func:`go_on`): its passes in order, each from its first
case to its last. Cut, the step keeps its :class:`Place` (the pass and the last case read) and the next sweep goes on
from there, so every pass is reached whatever the ones before it took. A round never wraps: it ends with the last case
of the last pass, and a case created behind the place waits for the next round. A round that took several sweeps is not
started again before the sweep completes (:meth:`Place.ended`), or the sweep would never have time for its other steps.
The sweep keeps the place only once the step is committed, so a cancelled step never skips a case whose close was
rolled back.

The round of the sweep itself is every step run once (:class:`SweepRound`, #7486): the steps it did are kept, so a sweep
that goes on runs the others only. It is forgotten one cadence after it started: a round abandoned, or held open by one
long step, never keeps the other steps waiting.
"""

from __future__ import annotations

import logging
import time
import uuid
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

#: Where the next sweep goes on in a cut step: ``<pass index>:<last case read, or empty>``.
PLACE_KEY = "ctem:cases:sweep-place:{vertical}:{step}"
#: How long a place is kept: past it the step starts again from its first pass and case.
PLACE_SECONDS = 24 * 3600
#: The round under way: ``<epoch seconds of its start>|<step>,<step>`` (the steps done).
ROUND_KEY = "ctem:cases:sweep-round:{vertical}"


@dataclass
class PassRun:
    """One bounded pass: the case it goes on after, then the last one it read, and whether it left cases unread."""

    after: uuid.UUID | None = None
    cut: bool = False


@dataclass(frozen=True)
class Place:
    """Where a cut step goes on: the index of its pass and the last case that pass read."""

    index: int = 0
    after: uuid.UUID | None = None

    def ended(self, passes: int) -> bool:
        """Whether the round of a step of *passes* passes is over, its place past the last one."""
        return self.index == passes


async def go_on(place: Place | None, passes: Sequence[Callable[[PassRun], Awaitable[None]]]) -> Place | None:
    """Run *passes* in order from *place*; where the first one cut stopped, ``None`` when the round ended."""
    start = place if place is not None and 0 <= place.index < len(passes) else Place()
    for index in range(start.index, len(passes)):
        run = PassRun(after=start.after if index == start.index else None)
        await passes[index](run)
        if run.cut:
            return Place(index, run.after)
    return None


async def read_place(vertical: str, step: str) -> Place | None:
    """The place the last sweep kept for *step*; ``None`` without one, unreadable or without Redis. Never raises."""
    try:
        from app.core.redis import redis_client

        raw = await (await redis_client()).get(PLACE_KEY.format(vertical=vertical, step=step))
        if raw is None:
            return None
        index, _sep, after = (raw.decode() if isinstance(raw, bytes) else str(raw)).partition(":")
        return Place(int(index), uuid.UUID(after) if after else None)
    except Exception:
        logger.debug(
            "CTEM sweep: the place of step '%s' is unreadable, it starts from its first case", step, exc_info=True
        )
        return None


async def keep_place(vertical: str, step: str, place: Place | None, *, seconds: int = PLACE_SECONDS) -> None:
    """Keep for *seconds* where *step* goes on, or forget it (``None``). Never raises."""
    try:
        from app.core.redis import redis_client

        client, key = await redis_client(), PLACE_KEY.format(vertical=vertical, step=step)
        if place is None:
            await client.delete(key)
        else:
            await client.set(key, f"{place.index}:{place.after or ''}", ex=seconds)
    except Exception:
        logger.debug("CTEM sweep: the place of step '%s' was not kept", step, exc_info=True)


@dataclass
class SweepRound:
    """A round of the sweep: when it started (epoch seconds) and the steps it did."""

    started: float = field(default_factory=time.time)
    done: set[str] = field(default_factory=set)

    def restart(self) -> None:
        """Owe every step again, from now."""
        self.started = time.time()
        self.done.clear()


async def read_round(vertical: str) -> SweepRound | None:
    """The round under way; ``None`` without one, unreadable or without Redis. Never raises."""
    try:
        from app.core.redis import redis_client

        raw = await (await redis_client()).get(ROUND_KEY.format(vertical=vertical))
        if raw is None:
            return None
        started, _sep, done = (raw.decode() if isinstance(raw, bytes) else str(raw)).partition("|")
        return SweepRound(float(started), {step for step in done.split(",") if step})
    except Exception:
        logger.debug("CTEM sweep: the round is unreadable, every step runs", exc_info=True)
        return None


async def keep_round(vertical: str, current: SweepRound | None, *, seconds: int = 0) -> None:
    """Keep the round until *seconds* after its start, or forget it (``None``, or past that). Never raises."""
    try:
        from app.core.redis import redis_client

        client, key = await redis_client(), ROUND_KEY.format(vertical=vertical)
        left = 0 if current is None else int(current.started + seconds - time.time())
        if current is None or left <= 0:
            await client.delete(key)
        else:
            await client.set(key, f"{current.started}|{','.join(sorted(current.done))}", ex=left)
    except Exception:
        logger.debug("CTEM sweep: the round was not kept", exc_info=True)


async def whole_cases(db: AsyncSession, query: Any, case_id: Any, limit: int) -> tuple[list[Any], bool]:
    """About *limit* signals of *query* (in case order, *case_id* its column of the case), and whether more may follow.

    A case is settled on all its signals or not at all: the last case of a full batch is left to the next one, and a
    case that fills the batch alone is read whole.
    """
    signals = list((await db.execute(query.limit(limit))).scalars().all())
    if len(signals) < limit:
        return signals, False
    first, last = signals[0].case_id, signals[-1].case_id
    if first == last:
        return list((await db.execute(query.where(case_id == first))).scalars().all()), True
    return [s for s in signals if s.case_id != last], True


async def cases_left(db: AsyncSession, query: Any, case_id: Any) -> int:
    """How many cases *query* still selects, *case_id* being its column of the case."""
    left = query.with_only_columns(case_id).order_by(None).distinct().subquery()
    return int((await db.execute(select(func.count()).select_from(left))).scalar_one())


__all__ = [
    "PLACE_KEY",
    "ROUND_KEY",
    "PassRun",
    "Place",
    "SweepRound",
    "cases_left",
    "go_on",
    "keep_place",
    "keep_round",
    "read_place",
    "read_round",
    "whole_cases",
]
