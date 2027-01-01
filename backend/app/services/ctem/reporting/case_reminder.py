# SPDX-License-Identifier: Apache-2.0

"""Who may change the reminder of a case: whoever may update the case.

A case reminder is a platform timer whose key names the case (``case_stall.REMINDER_PREFIXES``). It is
part of its case, so arming, moving or cancelling it asks what an update of the case asks: the right to
change cases (``access.refusal``), then the case as the person sees it (``cases_view.user_sees_case``,
a demo copy for administrators alone). Both are read for the person the chat turn or the run acts for,
whatever agent, fleet or assignment holds the tool. The case row is locked first, as an update locks it,
so the answer still holds when the timer is written in the same transaction.
"""

from __future__ import annotations

import uuid
from typing import TYPE_CHECKING

from app.services.ctem.cases import case_locks, case_stall, cases_store, recompute_answer
from app.services.ctem.core import access
from app.services.ctem.reporting import cases_view
from app.services.organizations import get_primary

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession


def is_reminder(key: str | None) -> bool:
    """Whether the timer *key* is the reminder of a case."""
    return bool(key) and str(key).startswith(case_stall.REMINDER_PREFIXES)


def _named_case(key: str) -> str:
    """The case id written in the reminder *key*; a suffix after it (``PREFIX<case id>:2``) is left out."""
    prefix = next(p for p in case_stall.REMINDER_PREFIXES if key.startswith(p))
    return key[len(prefix) :].split(":", 1)[0].strip()


async def change_refusal(db: AsyncSession, user_id: object, key: str) -> str | None:
    """Why *user_id* may not arm, move or cancel the reminder *key*, ``None`` when they may.

    The case stays locked until the transaction of *db* ends: the caller writes the timer in it.
    """
    reason = await access.refusal(db, user_id, write=True)
    if reason is not None:
        return reason
    named = _named_case(key)
    try:
        case_id = uuid.UUID(named)
    except ValueError:
        return f"No case {named}: the key of a reminder ends with the full id of its case."
    if await cases_view.user_sees_case(db, user_id, case_id, for_update=True):
        return None
    primary = await get_primary(db)
    merged = await cases_store.merged_into(db, case_id, organization_id=primary.id) if primary is not None else None
    return merged.answer() if merged is not None else f"No case {named}."


async def busy_answer(exc: BaseException, key: str) -> str | None:
    """What a case update answers when another write holds the case, ``None`` when *exc* is another error."""
    return await recompute_answer.busy_answer_now(_named_case(key)) if case_locks.is_lock_wait(exc) else None
