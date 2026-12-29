# SPDX-License-Identifier: Apache-2.0

"""A database session apart from the caller's."""

from __future__ import annotations

from typing import Any


def open_session() -> Any:
    """A database session of its own, for a refresh that outlives the request that started it."""
    from app.core.database import async_session

    return async_session()
