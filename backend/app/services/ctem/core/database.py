# SPDX-License-Identifier: Apache-2.0

"""Which database a session runs on."""

from __future__ import annotations

from sqlalchemy.ext.asyncio import AsyncSession


def is_postgres(db: AsyncSession) -> bool:
    """Whether *db* runs on PostgreSQL, the only database the advisory locks exist on."""
    get_bind = getattr(db, "get_bind", None)
    if get_bind is None:
        return False
    try:
        return bool(get_bind().dialect.name == "postgresql")
    except Exception:  # a session with no bind: nothing to serialise against
        return False
