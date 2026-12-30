# SPDX-License-Identifier: Apache-2.0

"""A share of the process's database connections for work that may hold two at a time.

Work that takes a second connection while it holds one can stop a whole process:
once as many callers as the pool has connections each hold their first one, none
gets its second and all wait until the pool timeout (#7308, #7325). A
:class:`PoolShare` lets only a few of them run at once, whatever the number of
callers; the others wait with no connection in hand.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.database import release_db_connection_before_loop

#: One turn per this many connections of the pool.
_CONNECTIONS_PER_TURN = 5


class Turn:
    """One caller's turn, which it can give up while it waits on an outside system."""

    def __init__(self, slots: asyncio.Semaphore) -> None:
        self._slots = slots
        self._held = False

    async def _take(self) -> None:
        await self._slots.acquire()
        self._held = True

    def _give_back(self) -> None:
        if self._held:
            self._held = False
            self._slots.release()

    @asynccontextmanager
    async def away(self, db: AsyncSession) -> AsyncIterator[None]:
        """Leave the turn and give *db*'s connection back for the time of the block, then take a turn again.

        Commits what *db* holds: enter it before anything is written.
        """
        await release_db_connection_before_loop(db)
        self._give_back()
        yield
        # What the block read on *db* goes back too: the next turn is waited for with no connection in hand.
        await release_db_connection_before_loop(db)
        await self._take()


class PoolShare:
    """The turns of one kind of work in this process, per event loop."""

    def __init__(self) -> None:
        self._slots: tuple[asyncio.AbstractEventLoop, asyncio.Semaphore] | None = None

    def _of_this_loop(self) -> asyncio.Semaphore:
        loop = asyncio.get_running_loop()
        if self._slots is None or self._slots[0] is not loop:
            pool = int(settings.db_pool_size) + int(settings.db_max_overflow)
            self._slots = (loop, asyncio.Semaphore(max(1, pool // _CONNECTIONS_PER_TURN)))
        return self._slots[1]

    @asynccontextmanager
    async def turn(self) -> AsyncIterator[Turn]:
        """One turn, taken before the first connection. Never nested: it could wait for itself."""
        turn = Turn(self._of_this_loop())
        await turn._take()
        try:
            yield turn
        finally:
            turn._give_back()
