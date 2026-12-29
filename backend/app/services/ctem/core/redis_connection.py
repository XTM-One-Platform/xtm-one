# SPDX-License-Identifier: Apache-2.0

"""The Redis client the CTEM state is kept with."""

from __future__ import annotations

from typing import Any


async def connect() -> Any:
    from app.core.redis import redis_client

    return await redis_client()
