# SPDX-License-Identifier: Apache-2.0

"""What kind of OpenAEV record the checks stored before #7475 name, read once in the background.

Such a check holds an OpenAEV id alone, which says neither simulation nor atomic test, so its page cannot be opened. This
pass asks OpenAEV and keeps the answer as the check's ``source``; a page view never asks. An id OpenAEV does not know is
kept as an empty source, so it is asked once. A read that fails is tried again on a later lap.
"""

from __future__ import annotations

import time
import uuid
from collections.abc import Awaitable, Callable
from typing import Any

from sqlalchemy import String, cast, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ctem_case import CtemCase
from app.services.ctem.cases import check_source, openaev_events
from app.services.ctem.scoping import exposure_rescan, openaev_injects

#: The ids one lap asks OpenAEV about, and the seconds before an id that could not be read is asked again.
BATCH = 20
RETRY_AFTER = 6 * 3600.0
#: Per process: a restart asks again.
_asked: dict[str, float] = {}

Reader = Callable[[str, str], Awaitable[Any]]


async def _type_of(integration_ids: list[str], ident: str, read: Reader) -> str | None:
    """The kind of the OpenAEV record *ident*, ``""`` when no OpenAEV holds it, ``None`` when that is not known."""
    unread = False
    for integration_id in integration_ids:
        for path, kind in (
            (f"/api/exercises/{ident}", check_source.SIMULATION),
            (f"/api/atomic-testings/{ident}", check_source.ATOMIC_TEST),
        ):
            found = await read(integration_id, path)
            if found is None:
                unread = True
            elif found is not openaev_injects.GONE:
                return kind
    return None if unread else ""


async def _write(db: AsyncSession, case_id: uuid.UUID, types: dict[str, str]) -> bool:
    """Keep *types* on the checks of the case, on the row as it is now."""
    case = (
        await db.execute(
            select(CtemCase)
            .where(CtemCase.id == case_id)
            .with_for_update(skip_locked=True)
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if case is None:
        return False
    checks: list[Any] = []
    for check in case.validations or []:
        ident = check_source.untyped_openaev_id(check)
        if ident in types:
            kind = types[str(ident)]
            source = {"platform": check_source.OPENAEV, "type": kind, "id": ident} if kind else {}
            check = {**check, check_source.SOURCE: source}
        checks.append(check)
    if checks == list(case.validations or []):
        return False
    case.validations = checks
    return True


async def resolve_types(
    db: AsyncSession,
    *,
    deadline: float | None = None,
    batch: int = BATCH,
    read: Reader | None = None,
    integration_ids: list[str] | None = None,
) -> int:
    """How many cases had a check's kind of record written. Commits each case; changes no state, result or decision."""
    ids = integration_ids if integration_ids is not None else await exposure_rescan._openaev_integrations(db)
    if not ids:
        return 0
    reader = read or openaev_events._read_object
    now = time.monotonic()
    for ident in [i for i, at in _asked.items() if now - at >= RETRY_AFTER]:
        del _asked[ident]
    rows = (
        await db.execute(
            select(CtemCase.id, CtemCase.validations)
            .where(cast(CtemCase.validations, String).ilike("%openaev%"))
            .order_by(CtemCase.created_at.desc(), CtemCase.id)
        )
    ).all()
    # The reads below wait on OpenAEV: no transaction is held across them.
    await db.commit()
    asked = written = 0
    for case_id, validations in rows:
        types: dict[str, str] = {}
        for ident in dict.fromkeys(filter(None, map(check_source.untyped_openaev_id, validations or []))):
            if ident in _asked:
                continue
            if asked >= batch or (deadline is not None and time.monotonic() >= deadline):
                break
            asked += 1
            kind = await _type_of(ids, ident, reader)
            if kind is None:
                _asked[ident] = time.monotonic()
            else:
                types[ident] = kind
        if types:
            written += int(await _write(db, case_id, types))
            await db.commit()
        if asked >= batch or (deadline is not None and time.monotonic() >= deadline):
            break
    return written
