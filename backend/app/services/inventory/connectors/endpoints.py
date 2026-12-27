# SPDX-License-Identifier: Apache-2.0

"""The endpoint managers, EDRs and CMDBs read as asset sources (#1556): one reader each, reached by source key.

Each row fills the identity keys of ``inventory.asset_identity`` (serial, hostname, FQDN, MAC, IP) so the
same device read from several of them merges into one asset. A new source is one reader and its line here.
"""

from __future__ import annotations

from typing import Any

from app.services.inventory.connectors import crowdstrike, servicenow, tanium
from app.services.inventory.connectors.source_access import AssetReader, connection_status_of, credential_of

_READER_OF: dict[str, AssetReader] = {
    tanium.TANIUM: tanium,
    crowdstrike.CROWDSTRIKE: crowdstrike,
    servicenow.SERVICENOW: servicenow,
}
SOURCES: tuple[str, ...] = tuple(_READER_OF)
#: Source -> the fixed values of its filters.
FILTER_VALUES: dict[str, dict[str, tuple[str, ...]]] = {
    source: reader.FILTER_VALUES for source, reader in _READER_OF.items()
}
#: Source -> its read, ``(token, filters, limit=)``.
READERS = {source: reader.read_assets for source, reader in _READER_OF.items()}


async def credential(db: Any, user_id: str, source: str) -> tuple[str | None, str]:
    """The compound token of *source*'s integration, or the reason."""
    return await credential_of(_READER_OF[source].ACCESS, db, user_id)


async def connection_status(db: Any, user_id: str, source: str) -> tuple[bool, str, str]:
    """Whether *source* has an integration this administrator may read with (no API call)."""
    return await connection_status_of(_READER_OF[source].ACCESS, db, user_id)
