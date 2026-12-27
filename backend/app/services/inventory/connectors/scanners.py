# SPDX-License-Identifier: Apache-2.0

"""The vulnerability scanners as inventory sources (#3928, slice 2): one reader each, reached by source key.

What their rows and tags hold is in :mod:`scanner_rows`; a new scanner is one reader and its line here.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from app.services.inventory.connectors import qualys, rapid7, tenable
from app.services.inventory.connectors.microsoft import EndpointRead
from app.services.inventory.connectors.source_access import AssetReader, connection_status_of, credential_of

_READERS: dict[str, AssetReader] = {tenable.TENABLE: tenable, qualys.QUALYS: qualys, rapid7.RAPID7: rapid7}
SOURCES: tuple[str, ...] = tuple(_READERS)
#: Source -> the fixed values of its filters.
FILTER_VALUES: dict[str, dict[str, tuple[str, ...]]] = {
    source: reader.FILTER_VALUES for source, reader in _READERS.items()
}


async def credential(db: Any, user_id: str, source: str) -> tuple[str | None, str]:
    """The compound token of *source*'s integration, or the reason."""
    return await credential_of(_READERS[source].ACCESS, db, user_id)


async def connection_status(db: Any, user_id: str, source: str) -> tuple[bool, str, str]:
    """Whether *source* has an integration this administrator may read with (no API call)."""
    return await connection_status_of(_READERS[source].ACCESS, db, user_id)


async def read_assets(token: str, filters: Mapping[str, Any], *, limit: int, source: str) -> EndpointRead:
    """The assets of *source*, ``limit`` rows at most."""
    return await _READERS[source].read_assets(token, dict(filters), limit=limit)
