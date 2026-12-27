# SPDX-License-Identifier: Apache-2.0

"""How an OAuth A2A partner connects."""

from __future__ import annotations

from typing import TYPE_CHECKING

from app.integrations.connection_adapter import ConnectionAdapter

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from app.models.integration import Integration


def _register() -> None:
    import app.integrations.providers.oauth_a2a  # noqa: F401 - registers on import


async def _client_edited(db: AsyncSession, integration: Integration) -> None:
    """A new outbound partner credential: its rejection no longer holds, the next mint
    is the test (#12346). An inbound row is left alone."""
    from app.a2a.client.credential_state import clear_on_credential_edit

    await clear_on_credential_edit(db, integration)


async def _issue_credential(db: AsyncSession, integration: Integration, rotate_client_id: bool) -> tuple[str, str]:
    from app.integrations.providers.oauth_a2a import mint_credential

    return await mint_credential(db, integration, rotate_client_id=rotate_client_id)


ADAPTER = ConnectionAdapter(register=_register, client_edited=_client_edited, issue_credential=_issue_credential)
