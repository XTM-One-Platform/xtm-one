# SPDX-License-Identifier: Apache-2.0

"""The state of a ticket as the case records it."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ctem_case import CtemCase

#: #5937: how many other cases a shared ticket names at most (the body sections, the comments).
SHARED_LIMIT = 20


async def cases_naming(
    db: AsyncSession, case: CtemCase, key: str, *conditions: Any, limit: int = 5 * SHARED_LIMIT
) -> list[CtemCase]:
    """The other cases of the organization whose ticket list names *key* and that meet *conditions*, by id."""
    execute = getattr(db, "execute", None)
    if not key or execute is None:
        return []
    from sqlalchemy import String, select
    from sqlalchemy import cast as sql_cast

    statement = (
        select(CtemCase)
        .where(
            CtemCase.organization_id == case.organization_id,
            CtemCase.demo.is_(False),
            CtemCase.id != case.id,
            *conditions,
            sql_cast(CtemCase.tickets, String).contains(f'"{key}"', autoescape=True),
        )
        .order_by(CtemCase.id)
        .limit(limit)
    )
    scalars = getattr(await execute(statement), "scalars", None)
    if scalars is None:
        return []
    return [row for row in scalars().all() if isinstance(row, CtemCase) and row.id != case.id]


#: The first retry of a failed creation waits this long; each failure doubles it (#2888).
RETRY_FIRST = timedelta(minutes=5)


def parsed_at(value: object) -> datetime | None:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=UTC)
    try:
        parsed = datetime.fromisoformat(str(value or ""))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)
