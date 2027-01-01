# SPDX-License-Identifier: Apache-2.0

"""The scope gate's read of the integration an administrator chose for signal scoring (#7563).

Nothing is asked unless a company-managed connection of a registered provider (``integrations/score_sources``)
is connected, its provider is not disabled, and its "Use for signal scoring" option is on. The three are read
at each call, so a connection taken off or switched off stops the calls at once. The calls go through the
integration: its own credential, rate limit and egress route.
"""

from __future__ import annotations

import logging
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from typing import Any, Final

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.integrations import score_sources
from app.integrations.score_sources import CveScores

logger = logging.getLogger(__name__)

LOOKUP_READ: Final = "read"
LOOKUP_NOT_CONNECTED: Final = "not connected"
LOOKUP_FAILED: Final = "the integration used for signal scoring did not answer"


@dataclass(frozen=True)
class ScoringConnection:
    """The connection signal scoring reads."""

    provider: str
    integration: Any


async def scoring_connection(db: AsyncSession) -> ScoringConnection | None:
    """The connection an administrator turned signal scoring on for, ``None`` when there is none."""
    from app.models.integration import Integration
    from app.models.platform_settings import PlatformSettings
    from app.services.integration_state import INTEGRATION_CONNECTED
    from app.services.vault import reveal_json_field

    disabled = (
        await db.execute(
            select(PlatformSettings.disabled_integration_providers)
            .order_by(PlatformSettings.created_at.asc(), PlatformSettings.id.asc())
            .limit(1)
        )
    ).scalar_one_or_none()
    providers = [p for p in score_sources.score_source_providers() if p not in set(disabled or [])]
    if not providers:
        return None
    rows = await db.execute(
        select(Integration)
        # access_restricted: bypass - a platform setting an administrator turned on, read for no acting user.
        .where(
            Integration.provider.in_(providers),
            Integration.status == INTEGRATION_CONNECTED,
            Integration.is_company_managed.is_(True),
            Integration.extra_config_enc.is_not(None),
        )
        .order_by(Integration.updated_at.desc(), Integration.id)
    )
    for integration in rows.scalars().all():
        if score_sources.turned_on(await reveal_json_field(integration, "extra_config_enc")):
            return ScoringConnection(provider=integration.provider, integration=integration)
    return None


async def read(
    db: AsyncSession, cves: Sequence[str], *, needs: Collection[str], timeout: float, release: bool = False
) -> tuple[tuple[str, CveScores], str]:
    """``((provider, scores), how the read went)`` for the CVEs of one signal; never raises.

    ``not connected`` when no connection is turned on: nothing is asked. *release* gives the database
    connection back before the calls.
    """
    nothing = ("", CveScores())
    provider = ""
    try:
        from app.core.egress import egress_route
        from app.services.relays import integration_egress_route
        from app.services.vault import reveal_field

        async with db.begin_nested():
            chosen = await scoring_connection(db)
            if chosen is None:
                return nothing, LOOKUP_NOT_CONNECTED
            provider = chosen.provider
            integration = chosen.integration
            route = await integration_egress_route(db, integration)
            token = (await reveal_field(integration, "api_key_enc") or "") if integration.api_key_enc else ""
        if release:
            from app.core.database import release_db_connection_before_loop

            await release_db_connection_before_loop(db)
        source = score_sources.score_source(provider)
        with egress_route(route):
            scores, complete = await source.signal_scores(token, cves, needs=needs, timeout=timeout)
    except Exception as exc:  # the gate never fails on a score source
        from app.services.ctem.scoping.scope_gate_store import _raise_if_session_unusable

        _raise_if_session_unusable(exc)
        logger.warning("CTEM scope gate: CVE scores not read from the integration: %s", type(exc).__name__)
        return (provider, CveScores()), LOOKUP_FAILED
    return (provider, scores), LOOKUP_READ if complete else LOOKUP_FAILED
