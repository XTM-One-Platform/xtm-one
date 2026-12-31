# SPDX-License-Identifier: Apache-2.0

"""Reading and locking the open cases."""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ctem_case import OPEN_STATES, CtemCase
from app.services.ctem.core import clock
from app.services.ctem.core.database import is_postgres
from app.services.ctem.risks import case_keys
from app.services.ctem.scoping import join_keys as ctem_join_keys
from app.services.ctem.scoping import same_upgrade


async def hold_key_lock(db: AsyncSession, organization_id: uuid.UUID, vertical: str, key: str) -> None:
    """Take the transaction-scoped advisory lock of one case key (#2558), PostgreSQL only.

    Two transactions that open the case of one fix (a listener delivery, a drain pass, a source
    recompute) meet here: the second waits for the first's commit, then finds its case and joins
    it, so one fix never opens two cases. Released at the commit or the rollback.
    """
    if not is_postgres(db):
        return
    from sqlalchemy import text

    lock = f"ctem-case-key:{organization_id}:{vertical}:{case_keys.canonical_key(key)}"
    await db.execute(text("SELECT pg_advisory_xact_lock(hashtext(:key))"), {"key": lock})


#: #6221: the open cases of each organization and vertical, read once per decision pass (:func:`open_cases_per_pass`).
#: ``None`` outside a pass: every read goes to the database, as before.
PASS_OPEN_CASES: ContextVar[dict[tuple[uuid.UUID, str], list[CtemCase]] | None] = ContextVar(
    "ctem_pass_open_cases", default=None
)


@contextmanager
def open_cases_per_pass() -> Iterator[None]:
    """#6221: inside the block, the open cases of an organization and vertical are read once.

    The new-signal recheck joined every held row to its covering case (:func:`join_held_signal`) with one
    read of every open case of the organization per row (0.15-0.25 s a row on ctem.one, 19 Dec 2026). A pass
    now reads them once; a case this pass opens is added (:func:`open_from_signal`) and a join's key change
    is on the same object, so the next row sees both. A row whose savepoint rolled back drops the read
    (:func:`forget_pass_open_cases`): its objects may be expired and are read again, never lazily.
    """
    token = PASS_OPEN_CASES.set({})
    try:
        yield
    finally:
        PASS_OPEN_CASES.reset(token)


def forget_pass_open_cases() -> None:
    """#6221: drop the open cases this pass holds (a savepoint rolled back); the next row reads them again."""
    held = PASS_OPEN_CASES.get()
    if held is not None:
        held.clear()


async def read_open_cases(db: AsyncSession, organization_id: uuid.UUID, vertical: str) -> list[CtemCase]:
    held = PASS_OPEN_CASES.get()
    if held is not None and (organization_id, vertical) in held:
        # A case this pass moved out of the open states (a resolve, a merge) is no longer joinable.
        return [case for case in held[(organization_id, vertical)] if case.state in OPEN_STATES]
    rows = list(
        (
            await db.execute(
                select(CtemCase)
                .where(
                    CtemCase.organization_id == organization_id,
                    CtemCase.vertical == vertical,
                    CtemCase.state.in_(OPEN_STATES),
                    # A demo case (#3475) takes no signal and no loop step.
                    CtemCase.demo.is_(False),
                )
                # #7243: a case this session loaded earlier shows the keys it holds now, not the ones it had then.
                .execution_options(populate_existing=True)
            )
        ).scalars()
    )
    if held is not None:
        held[(organization_id, vertical)] = rows
    return list(rows)


def age(case: CtemCase) -> tuple[datetime, str]:
    """The order of the open cases that hold one key, oldest first (pure)."""
    return clock.as_utc(case.created_at) or datetime.max.replace(tzinfo=UTC), str(case.id)


def forget_open_cases(organization_id: uuid.UUID, vertical: str) -> None:
    """#6221: drop the pass's read of one organization's open cases; its next :func:`read_open_cases` reads them fresh."""
    held = PASS_OPEN_CASES.get()
    if held is not None:
        held.pop((organization_id, vertical), None)


async def still_open(db: AsyncSession, case: CtemCase) -> bool:
    """Whether *case*, found open a moment ago, still is; it then stays so until the caller's commit (#7456).

    A close holds the case row until its commit, and nothing the finder read says so: a signal joining meanwhile
    would land on a case that closes without anyone having seen it. ``FOR KEY SHARE`` is the lock the new member
    row takes on its case anyway: it waits for a close and never for another join.
    """
    if not is_postgres(db):
        return True
    query = select(CtemCase.state).where(CtemCase.id == case.id).with_for_update(read=True, key_share=True)
    if (await db.execute(query)).scalar_one_or_none() in OPEN_STATES:
        return True
    forget_open_cases(case.organization_id, case.vertical)
    return False


async def add_keys(db: AsyncSession, case: CtemCase, *keys: str) -> bool:
    """Add *keys* to an open *case*, to the keys its row holds now, read again under its lock (#7243).

    ``keys`` is written back whole, so a copy read before another transaction committed (a merge, a pass that
    holds its open cases) would erase what that one added. False when the case was merged away or closed
    meanwhile: nothing was written, and the pass reads its open cases again.
    """
    held = await locked_case(db, case.id)
    if held is None or held.state not in OPEN_STATES:
        forget_open_cases(case.organization_id, case.vertical)
        return False
    missing = [k for k in dict.fromkeys(keys) if k not in (held.keys or [])]
    if missing:
        held.keys = [*(held.keys or []), *missing]
    return True


async def open_case_for_key(
    db: AsyncSession, organization_id: uuid.UUID, vertical: str, key: str, aliases: tuple[str, ...] = ()
) -> CtemCase | None:
    rows = await read_open_cases(db, organization_id, vertical)
    for case in rows:
        if key in ctem_join_keys.join_keys(case):
            return case
    # #2558: the same CVE under another spelling (its STIX id, a name) joins the open case and adds the key.
    wanted = {case_keys.canonical_key(key), *aliases}
    for case in rows:
        if any(k in wanted or case_keys.canonical_key(k) in wanted for k in ctem_join_keys.join_keys(case)):
            if not await add_keys(db, case, key):  # its keys are on another case now, or on none
                return await open_case_for_key(db, organization_id, vertical, key, aliases)
            return case
    # The same fix of the same product under another spelling (vendor present or absent, label case)
    # joins the open case and adds its key there, so one fix never holds two SLAs (#2037).
    for case in rows:
        if any(same_upgrade.same_product_key(key, k) for k in ctem_join_keys.join_keys(case)):
            if not await add_keys(db, case, key):
                return await open_case_for_key(db, organization_id, vertical, key, aliases)
            return case
    return None


async def locked_case(db: AsyncSession, case_id: uuid.UUID) -> CtemCase | None:
    """The case row read locked until the caller's commit (#2373), its attributes refreshed.

    Every write of a case reads it this way before it decides from its state:
    a concurrent write of the same case (a tool call, the API, a loop pass)
    waits for this one's commit, then reads the state it left, so a ``state``
    event never carries a ``from`` the case had already left.
    """
    return await db.get(CtemCase, case_id, with_for_update=True, populate_existing=True)
