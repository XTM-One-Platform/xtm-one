# SPDX-License-Identifier: Apache-2.0

"""The reader of the device sources ``connectors.endpoints`` serves (#1556, #6761)."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.services.inventory.connectors import endpoints
from app.services.inventory.connectors.reading import READ_ALL, CredentialReader, DevicesRead


class _EndpointReader(CredentialReader):
    async def connection(self, db: AsyncSession, user_id: str, source: str) -> tuple[bool, str, str]:
        return await endpoints.connection_status(db, user_id, source)

    async def credential(self, db: AsyncSession, user_id: str, source: str) -> tuple[str | None, str]:
        return await endpoints.credential(db, user_id, source)

    async def assets(self, token: str, source: str, filters: dict[str, Any]) -> DevicesRead:
        return await endpoints.READERS[source](token, filters, limit=READ_ALL)

    def filter_values(self, source: str) -> Mapping[str, tuple[str, ...]]:
        return endpoints.FILTER_VALUES[source]


READER = _EndpointReader("device")
