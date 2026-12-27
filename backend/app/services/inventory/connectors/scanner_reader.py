# SPDX-License-Identifier: Apache-2.0

"""The reader of the vulnerability scanners ``connectors.scanners`` serves (#3928, #6761)."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.services.inventory.connectors import scanners
from app.services.inventory.connectors.reading import READ_ALL, CredentialReader, DevicesRead


class _ScannerReader(CredentialReader):
    async def connection(self, db: AsyncSession, user_id: str, source: str) -> tuple[bool, str, str]:
        return await scanners.connection_status(db, user_id, source)

    async def credential(self, db: AsyncSession, user_id: str, source: str) -> tuple[str | None, str]:
        return await scanners.credential(db, user_id, source)

    async def assets(self, token: str, source: str, filters: dict[str, Any]) -> DevicesRead:
        return await scanners.read_assets(token, filters, limit=READ_ALL, source=source)

    def filter_values(self, source: str) -> Mapping[str, tuple[str, ...]]:
        return scanners.FILTER_VALUES[source]


READER = _ScannerReader("asset")
