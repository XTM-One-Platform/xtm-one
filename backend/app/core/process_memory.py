# SPDX-License-Identifier: Apache-2.0

"""Memory a process freed, given back to the system."""

from __future__ import annotations

import functools


@functools.cache
def _libc() -> object | None:
    try:
        import ctypes

        return ctypes.CDLL("libc.so.6")
    except OSError:
        return None


def release_freed_memory() -> bool:
    """Give back to the system the memory this process freed: ``malloc_trim(0)`` where glibc offers it.

    The C library keeps what Python and numpy free in its heaps for reuse: a render process composing a 2160p
    screen insert grew 1.6 GiB, and held it through the scenes after. ``False`` where there is no such call.
    The call leaves the interpreter lock to the other threads; one that allocates from the heap being trimmed waits.
    """
    libc = _libc()
    trim = getattr(libc, "malloc_trim", None)
    if trim is None:
        return False
    return bool(trim(0))
