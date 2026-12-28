# SPDX-License-Identifier: Apache-2.0

"""How HiBob connects."""

from __future__ import annotations

from app.integrations.connection_adapter import ConnectionAdapter
from app.integrations.directory import DirectoryProfile


async def _lookup(token: str, email: str) -> DirectoryProfile | None:
    from app.integrations.providers.hibob import lookup_directory_profile

    return await lookup_directory_profile(token, email)


ADAPTER = ConnectionAdapter(directory_lookup=_lookup)
