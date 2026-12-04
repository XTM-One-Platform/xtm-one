# SPDX-License-Identifier: Apache-2.0

"""AI Gateway usage - the pages of an AI Gateway integration (``/integrations/{id}/ai-gateway-usage``).

What this platform consumes on a Filigran AI Gateway, as the gateway's customer: calls, errors,
tokens and cost per day and per model, and the models the gateway offers it. The gateway answers
each caller about itself only (``integrations/providers/ai_gateway_usage.py``).

Who may do what:

* every route: a person who sees the integration; AI must be on (``require_ai_enabled``), as the
  pages reach a model gateway;
* the reader's own usage: anyone who sees it, signed as the platform's LLM provider signs their
  calls. With an API token set, the gateway counts every call as the token's, so there is no
  per-person usage (409);
* the platform-wide usage: with the platform's identity, an admin on a company-managed
  integration or one they own - the JWT then carries the gateway's platform-wide scope, so it is
  never sent to a URL somebody else chose; with an API token, a person who manages the
  integration (``helpers.can_manage``), as the token's usage is the integration's.

Refusals come back as 424 (429 when the gateway rate limits, 409 for configuration) with
``detail = {code, message}``: a fixed sentence per kind of failure. Never 401 or 502, which the web
client reads as an expired session and a backend outage.
"""

from __future__ import annotations

import logging
import time
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_user, require_ai_enabled
from app.api.v1.helpers import can_manage, get_user_group_ids, get_user_integration
from app.api.v1.schemas.ai_gateway_usage import ModelsResponse, OverviewResponse, UsageResponse, UsageScope
from app.core.database import get_db
from app.core.egress import EgressRoute, egress_route
from app.core.xtm_auth import issue_xtm_jwt
from app.integrations.connectivity import ProbeContext, ProbeResult, register_connectivity
from app.integrations.providers import ai_gateway_usage as client
from app.models.integration import Integration
from app.models.user import User
from app.services.vault import reveal_json_field

logger = logging.getLogger(__name__)

router = APIRouter()

_NOT_FOUND = "Integration not found"

_STATUS_BY_KIND = {"rate_limited": status.HTTP_429_TOO_MANY_REQUESTS}


def _failure(code: str, message: str, status_code: int) -> HTTPException:
    return HTTPException(status_code=status_code, detail={"code": f"ai_gateway_usage_{code}", "message": message})


def _upstream_failure(exc: client.AIGatewayUsageError) -> HTTPException:
    logger.info("AI Gateway usage: %s (%s)", exc.kind, exc.detail[:300])
    return _failure(exc.kind, exc.public_message, _STATUS_BY_KIND.get(exc.kind, status.HTTP_424_FAILED_DEPENDENCY))


@dataclass(frozen=True)
class _Gateway:
    integration: Integration
    base_url: str
    #: The integration's API token; ``None``: the platform signs a JWT per request.
    api_token: str | None
    can_manage: bool
    route: EgressRoute | None

    def may_read_platform(self, user: User) -> bool:
        if self.api_token:
            return self.can_manage
        return bool(user.is_admin and (self.integration.is_company_managed or self.integration.user_id == user.id))

    def bearer(self, user: User, *, platform_wide: bool = False) -> str:
        if self.api_token:
            return self.api_token
        if not platform_wide:
            return issue_xtm_jwt(user.id, user.email, self.base_url)
        # The one place this platform signs the issuer-wide scope: into the JWT of a platform-wide
        # read by a reader allowed it, never anywhere else (``test_ai_gateway_usage``).
        if not self.may_read_platform(user):
            raise PermissionError("platform-wide usage read without the right to it")
        return issue_xtm_jwt(user.id, user.email, self.base_url, scope=client.ISSUER_USAGE_SCOPE)


async def _gateway(db: AsyncSession, user: User, integration_id: str) -> _Gateway:
    group_ids = await get_user_group_ids(db, user.id)
    integration = await get_user_integration(db, user.id, integration_id, group_ids, is_admin=user.is_admin)
    if integration.provider != client.PROVIDER:
        raise HTTPException(status_code=404, detail=_NOT_FOUND)
    extra = await reveal_json_field(integration, "extra_config_enc") if integration.extra_config_enc else None
    extra = extra if isinstance(extra, dict) else {}
    base_url = client.normalize_base_url(extra.get(client.BASE_URL_FIELD))
    if base_url is None:
        raise _failure(
            "url_missing",
            "Set the AI Gateway URL (https) in the Configuration tab.",
            status.HTTP_409_CONFLICT,
        )
    token = extra.get(client.TOKEN_FIELD)
    from app.services.relays import integration_egress_route

    return _Gateway(
        integration=integration,
        base_url=base_url,
        api_token=token.strip() if isinstance(token, str) and token.strip() else None,
        can_manage=can_manage(user, integration, group_ids),
        route=await integration_egress_route(db, integration),
    )


@router.get("/{integration_id}/ai-gateway-usage/overview", response_model=OverviewResponse)
async def get_overview(
    integration_id: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    _ai_gate: None = Depends(require_ai_enabled),
) -> OverviewResponse:
    """How this integration reaches the gateway, and which usage the reader may open."""
    gw = await _gateway(db, user, integration_id)
    return OverviewResponse(
        gateway_url=gw.base_url,
        auth="api_token" if gw.api_token else "platform_identity",
        per_person=gw.api_token is None,
        can_read_platform=gw.may_read_platform(user),
    )


@router.get("/{integration_id}/ai-gateway-usage/usage", response_model=UsageResponse)
async def get_usage(
    integration_id: str,
    scope: UsageScope = "me",
    days: Annotated[int, Query(ge=1, le=90)] = 30,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    _ai_gate: None = Depends(require_ai_enabled),
) -> UsageResponse:
    """Calls, errors, tokens and cost of the last *days* UTC days, today included."""
    gw = await _gateway(db, user, integration_id)
    platform_wide = scope == "platform"
    if platform_wide and not gw.may_read_platform(user):
        raise _failure(
            "platform_forbidden",
            (
                "Only the people who manage this integration can open the usage of its API token."
                if gw.api_token
                else "Only an admin can open the platform's usage, on a company-managed integration or one they own."
            ),
            status.HTTP_403_FORBIDDEN,
        )
    if not platform_wide and gw.api_token:
        raise _failure(
            "no_per_person",
            "This integration calls the AI Gateway with an API token, which the gateway counts as one caller: open the platform's usage.",
            status.HTTP_409_CONFLICT,
        )
    first_day = (datetime.now(UTC) - timedelta(days=days - 1)).replace(hour=0, minute=0, second=0, microsecond=0)
    try:
        with egress_route(gw.route):
            summary = await client.get_usage_summary(
                gw.base_url,
                gw.bearer(user, platform_wide=platform_wide),
                platform_wide=platform_wide,
                since=int(first_day.timestamp()),
            )
    except client.AIGatewayUsageError as exc:
        raise _upstream_failure(exc) from exc
    return UsageResponse(scope=scope, days=days, **summary)


@router.get("/{integration_id}/ai-gateway-usage/models", response_model=ModelsResponse)
async def list_models(
    integration_id: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    _ai_gate: None = Depends(require_ai_enabled),
) -> ModelsResponse:
    """The models the gateway offers the reader's calls (or the API token's)."""
    gw = await _gateway(db, user, integration_id)
    try:
        with egress_route(gw.route):
            models = await client.list_models(gw.base_url, gw.bearer(user))
    except client.AIGatewayUsageError as exc:
        raise _upstream_failure(exc) from exc
    return ModelsResponse(models=models)


# ---------------------------------------------------------------------------
# Test Connection
# ---------------------------------------------------------------------------


async def _probe(ctx: ProbeContext) -> ProbeResult:
    """Whether the gateway answers the tester's usage read (the cheapest call that needs the summary)."""
    integration, db = ctx.integration, ctx.db
    if integration is None or db is None or not ctx.acting_user_id:
        return ProbeResult.failed("Test the AI Gateway from its integration page.")
    user = await db.get(User, uuid.UUID(str(ctx.acting_user_id)))
    if user is None:
        return ProbeResult.failed("Test the AI Gateway from its integration page.")
    try:
        gw = await _gateway(db, user, str(integration.id))
        with egress_route(gw.route):
            await client.get_usage_summary(
                gw.base_url, gw.bearer(user), platform_wide=bool(gw.api_token), since=int(time.time()) - 86_400
            )
    except HTTPException as exc:
        detail = exc.detail
        return ProbeResult.failed(str(detail.get("message") if isinstance(detail, dict) else detail))
    except client.AIGatewayUsageError as exc:
        logger.info("AI Gateway usage test: %s (%s)", exc.kind, exc.detail[:300])
        return ProbeResult.failed(exc.public_message)
    return ProbeResult.ok("The AI Gateway answers this platform's calls and reports their usage.")


register_connectivity(client.PROVIDER, _probe)
