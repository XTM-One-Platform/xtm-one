# SPDX-License-Identifier: Apache-2.0

"""The credentials a connected Filigran product is read with, as one person."""

from __future__ import annotations

import logging
import uuid

from sqlalchemy import case, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import release_db_connection_before_loop
from app.core.db_availability import recover_failed_read
from app.core.utils import format_exception_message
from app.models.integration import Integration
from app.services.integration_tools import _get_token, run_as_headers

logger = logging.getLogger(__name__)


async def user_creds(
    db: AsyncSession,
    user_id: str,
    provider: str,
    *,
    release: bool = True,
    integration_id: uuid.UUID | None = None,
) -> tuple[str, dict[str, str]] | None:
    """Resolve ``(base_url, auth_headers)`` for *provider*, scoped to *user_id*.

    Finds the company-managed integration for the provider and asks
    ``integration_tools._get_token`` for a token. For a ``platform_managed``
    integration this mints a per-user Ed25519 JWT (the user's identity), so the
    platform returns data scoped to that user. Returns ``None`` when the product
    is not registered or no token can be minted (e.g. no user context).

    *release* False keeps the caller's transaction open: a caller inside a
    savepoint (the CTEM scope gate, which decides a signal in ``begin_nested``)
    must never have its session committed under it. *integration_id* reads that
    integration alone, when the caller knows the one it uses.
    """
    # Deterministic + non-fatal: there is no uniqueness constraint on
    # (provider, is_company_managed), so use order_by + limit(1) / first()
    # rather than scalar_one_or_none(), which would raise MultipleResultsFound
    # (500 on the dashboard) if duplicates ever exist.
    from app.api.v1.helpers import integration_visible_filter

    result = await db.execute(
        select(Integration)
        .where(
            Integration.provider == provider,
            # access_restricted: honoured - a restricted row serves its grantees only.
            Integration.is_company_managed.is_(True),
            await integration_visible_filter(db, user_id),
            *([Integration.id == integration_id] if integration_id is not None else []),
        )
        # A registered (platform_managed) row is preferred: it mints the
        # user's own JWT. Without one, a company-managed row (a static key on
        # an unregistered deployment) serves the posture as it always did.
        .order_by(
            case((Integration.auth_type == "platform_managed", 0), else_=1),
            Integration.created_at,
        )
        .limit(1)
    )
    integ = result.scalars().first()
    if not integ:
        logger.info("CTEM %s: no company-managed integration registered — skipping", provider)
        return None
    try:
        token = await _get_token(db, str(integ.id), provider, user_id=user_id)
    except Exception as exc:  # never let one provider break the dashboard
        logger.warning("CTEM: token resolution failed for %s: %s", provider, format_exception_message(exc))
        await recover_failed_read(db, exc)
        return None
    if not token or "||" not in token:
        logger.info(
            "CTEM %s: could not mint a per-user token for user %s (integration %s, auth_type=%s) — skipping",
            provider,
            user_id,
            integ.id,
            integ.auth_type,
        )
        return None
    base_url, _, api_token = token.partition("||")
    base_url = base_url.rstrip("/")
    if not base_url or not api_token:
        logger.info(
            "CTEM %s: integration %s is missing a base_url or token — skipping",
            provider,
            integ.id,
        )
        return None
    # Creds are resolved; the caller (a CTEM collector) now runs a long sequence
    # of httpx calls to OpenCTI/OpenAEV (~20-30s) with NO further DB use. Release
    # the pooled DB connection first - mirroring release_db_connection_before_loop
    # for the agentic loop - so a live collection never pins a connection across
    # that external I/O. Pinning it was the root cause of the dashboard pool
    # exhaustion under concurrent loads. SQLAlchemy transparently re-acquires a
    # connection on the session's next use (the post-collection snapshot write).
    if release:
        await release_db_connection_before_loop(db)
    # A platform_managed row's headers carry the JWT re-minter (its own DB session, never this
    # one), so a collection or a destination push that outlives the token keeps going (#5072).
    return base_url, run_as_headers(integ, user_id, api_token)
