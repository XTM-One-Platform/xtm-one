# SPDX-License-Identifier: Apache-2.0

"""Locking the cases a write changes, and telling a lock wait from another error (#2517, #7243)."""

from __future__ import annotations

import logging
import uuid
from collections.abc import Iterable

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ctem_case import OPEN_STATES, CtemCase

logger = logging.getLogger(__name__)

#: How long a write of one case waits for its row while another transaction holds it (#2517).
#: Without it a ``FOR UPDATE`` waits the connection's whole ``statement_timeout`` (30 s).
CASE_LOCK_TIMEOUT = "5s"


def is_lock_wait(exc: BaseException) -> bool:
    """A PostgreSQL lock or statement timeout (``55P03`` lock_not_available, ``57014`` query_canceled), or a
    deadlock PostgreSQL broke (``40P01``, #7243): its transaction was rolled back whole and can be made again.

    Reads the SQLAlchemy wrapper, the driver error it carries and that error's cause,
    so an asyncpg ``LockNotAvailableError`` or ``QueryCanceledError`` is found whichever
    layer raised it.
    """
    seen: list[BaseException] = []
    current: BaseException | None = exc
    while current is not None and current not in seen and len(seen) < 5:
        seen.append(current)
        code = getattr(current, "sqlstate", None) or getattr(current, "pgcode", None)
        name = type(current).__name__
        if code in {"55P03", "57014", "40P01"} or "LockNotAvailable" in name or "QueryCanceled" in name:
            return True
        current = getattr(current, "orig", None) or current.__cause__
    return False


async def locked_cases(
    db: AsyncSession, case_ids: Iterable[uuid.UUID], *, organization_id: uuid.UUID, vertical: str
) -> dict[uuid.UUID, CtemCase]:
    """The named cases of one vertical, locked until the caller's transaction ends and read again (#7243).

    For a write of several cases: the lists written back whole (``keys``, ``pinned_issues``, ``tickets``) come
    from what the last writer committed. The rows are locked in id order, so two such writes never wait for each
    other in a circle. A case that is gone, or of another organization or vertical, is absent from the answer.
    A change of this session not flushed yet is written first by the autoflush, never overwritten.

    The wait is bounded as in ``cases_store.get_case``, for this read alone: a sweep folds inside a longer transaction,
    whose later waits (``open_cases.hold_key_lock``) keep the limit they had.
    """
    query = (
        select(CtemCase)
        .where(
            CtemCase.id.in_(set(case_ids)),
            CtemCase.organization_id == organization_id,
            CtemCase.vertical == vertical,
            CtemCase.demo.is_(False),
        )
        .order_by(CtemCase.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    before = await _lock_wait(db)
    await bound_case_lock_wait(db)
    cases = {c.id: c for c in (await db.execute(query)).scalars()}
    if before is not None:  # a failed wait needs none of this: its rollback puts the setting back
        await db.execute(text("SELECT set_config('lock_timeout', :timeout, true)"), {"timeout": before})
    return cases


async def _lock_wait(db: AsyncSession) -> str | None:
    """The lock timeout in force in this transaction; ``None`` off PostgreSQL."""
    bind = getattr(db, "bind", None)
    if getattr(getattr(bind, "dialect", None), "name", None) != "postgresql":
        return None
    return str(await db.scalar(text("SELECT current_setting('lock_timeout')")))


async def bound_case_lock_wait(db: AsyncSession) -> None:
    """Fail a case row lock after :data:`CASE_LOCK_TIMEOUT` (SQLSTATE 55P03) instead of the 30 s statement timeout."""
    bind = getattr(db, "bind", None)
    if getattr(getattr(bind, "dialect", None), "name", None) == "postgresql":
        await db.execute(text("SELECT set_config('lock_timeout', :timeout, true)"), {"timeout": CASE_LOCK_TIMEOUT})


async def held_for_rekey(db: AsyncSession, case: CtemCase) -> bool:
    """Lock and read again an open case a sweep re-keys with no other case folded into it (#7243).

    A fold does it in ``merge_cases``. False (logged) leaves the case to the next sweep: another transaction
    holds it past the lock wait, merged it away or closed it. In a savepoint, so the pass goes on.
    """
    try:
        async with db.begin_nested():
            held = await locked_cases(db, [case.id], organization_id=case.organization_id, vertical=case.vertical)
    except Exception:
        logger.warning("CTEM case %s not re-keyed; the next sweep retries", case.id, exc_info=True)
        return False
    return case.id in held and case.state in OPEN_STATES
