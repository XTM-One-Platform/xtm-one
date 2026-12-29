# SPDX-License-Identifier: Apache-2.0

"""Whether case opening is paused."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

#: #6221 slice 2: inside :func:`paused_verticals_per_pass`, the switch read once for the decision batch (a one-item
#: list once read, empty before), never kept past it.
_PASS_PAUSED: ContextVar[list[set[str]] | None] = ContextVar("ctem_case_opening_pass_paused", default=None)


@contextmanager
def paused_verticals_per_pass() -> Iterator[None]:
    """#6221 slice 2: inside it, :func:`paused_verticals` reads the switch once, not once per decided signal.

    The recheck's decision batch (``ctem_scope_gate_store.decide_reads_per_pass``) read ``PlatformSettings`` for
    every held row it joined. Its caller drops the read at each commit (:func:`forget_pass_paused`), so a pause an
    administrator commits is seen from the batch's next checkpoint on, as a drain sees it from its next pass. Outside
    the context (a drain, a sweep, a recording) every call reads the switch fresh, as before (#2536).
    """
    token = _PASS_PAUSED.set([])
    try:
        yield
    finally:
        _PASS_PAUSED.reset(token)


def forget_pass_paused() -> None:
    """#6221 slice 2: the batch committed: the next :func:`paused_verticals` reads the switch again."""
    held = _PASS_PAUSED.get()
    if held is not None:
        held.clear()


async def paused_verticals(db: AsyncSession) -> set[str]:
    """The verticals whose case opening an administrator paused (empty: on everywhere)."""
    held = _PASS_PAUSED.get()
    if held:
        return set(held[0])
    paused = await read_paused_verticals(db)
    if held is not None:
        held.append(set(paused))
    return paused


async def read_paused_verticals(db: AsyncSession) -> set[str]:
    """The stored read behind :func:`paused_verticals` (the unit suite stubs that one; tests/conftest.py)."""
    from app.models.platform_settings import PlatformSettings

    # A column read, never the session's identity-map copy of the row: a drain or a sweep that holds
    # its transaction for seconds sees the switch an administrator committed meanwhile (#2536).
    stored = await db.scalar(
        select(PlatformSettings.ctem_case_opening)
        .order_by(PlatformSettings.created_at.asc(), PlatformSettings.id.asc())
        .limit(1)
    )
    return {str(vertical) for vertical, on in (stored or {}).items() if on is False}


async def is_on(db: AsyncSession, vertical: str) -> bool:
    """True when case opening runs for *vertical* (the default)."""
    return vertical not in await paused_verticals(db)
