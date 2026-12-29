# SPDX-License-Identifier: Apache-2.0

"""One build for every request that asks the same thing at the same time (#7315).

A browser reload abandons its requests, but the server still answers them: a page reloaded five times built the same
answer five times at once, each build holding every case of the organization in memory.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Hashable


class SharedReads[K: Hashable, T]:
    """The builds in flight on this worker, one per key.

    A request that arrives while the build of its key runs waits for that build. A request that arrives after it ended
    starts another one, so a change committed before a request is never missed: nothing is kept once a build ends.
    """

    def __init__(self) -> None:
        self._in_flight: dict[K, asyncio.Task[T]] = {}

    def __len__(self) -> int:
        return len(self._in_flight)

    def joins(self, key: K) -> bool:
        """Whether a read of *key* now would wait for a build already running."""
        return key in self._in_flight

    async def read(self, key: K, build: Callable[[], Awaitable[T]]) -> T:
        """The answer of the build of *key*: the one in flight, else *build*, started here.

        *build* opens its own database session: it outlives the request that started it. The answer is shared, so a
        caller never changes it.
        """
        task = self._in_flight.get(key)
        if task is None:

            async def run() -> T:
                return await build()

            task = asyncio.create_task(run(), name=f"ctem-shared-read:{key}")
            self._in_flight[key] = task
            task.add_done_callback(lambda done: self._ended(key, done))
        # Shielded: a client that goes away never cancels the build the other requests wait for.
        return await asyncio.shield(task)

    def _ended(self, key: K, done: asyncio.Task[T]) -> None:
        self._in_flight.pop(key, None)
        if not done.cancelled():
            done.exception()  # read here: every request may have gone away before the build failed
