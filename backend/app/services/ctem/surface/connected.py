# SPDX-License-Identifier: Apache-2.0

"""The connected integrations of a source."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass

from sqlalchemy.ext.asyncio import AsyncSession

from app.services.ctem.signals import signal_sources
from app.services.ctem.surface import source_kind


@dataclass(frozen=True)
class Connected:
    """One connected integration of a source."""

    integration_id: str
    #: The credential of its owner, ``""`` when none is stored: a read that failed, for the caller to count.
    token: str


async def walk(
    db: AsyncSession, provider: str, organization_id: uuid.UUID, *, keeps: Callable[[str], bool] | None = None
) -> AsyncIterator[Connected]:
    """Each connected integration of *provider* its ``<provider>:sync`` source keeps, in the order of their ids.

    An integration taken off the source in the drawer (#2736), one *keeps* refuses and one deleted meanwhile are
    left out. The token is for the integration's owner and only reads.
    """
    from app.models.integration import Integration
    from app.services.integration_tools import _get_token

    connected = await signal_sources.platform_connected_ids(db, (provider,))
    taken_off = await signal_sources.excluded_integrations(db, organization_id)
    for integration_id in sorted(connected.get(provider) or set()):
        if signal_sources.integration_excluded(taken_off, provider, source_kind.SOURCE_KIND, "", integration_id):
            continue
        if keeps is not None and not keeps(integration_id):
            continue
        integration = await db.get(Integration, uuid.UUID(integration_id))
        if integration is None:
            continue
        owner = str(integration.user_id) if integration.user_id else None
        token = await _get_token(db, integration_id, provider, user_id=owner, integ=integration)
        yield Connected(integration_id, str(token or "").strip())
