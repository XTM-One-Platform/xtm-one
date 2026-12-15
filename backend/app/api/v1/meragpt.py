# SPDX-License-Identifier: Apache-2.0

"""MeraGPT console - the pages of a MeraGPT integration (``/integrations/{id}/meragpt``).

Whether MeraGPT knows the API key, the model catalog (what each model does,
its prices and context window), one request the key made, and the platform
MeraGPT LLM provider the integration feeds.

Who may do what:

* every route: the caller manages the integration (``helpers.can_manage``). An
  integration the caller cannot see is unknown (404); one they see and may not
  manage is a 403. MeraGPT is an AI provider, so AI must be on
  (``require_ai_enabled``);
* feeding the platform LLM provider: an admin, from a company-managed
  integration (``services/meragpt_llm_provider.py``, the routes' logic in
  ``api/v1/integration_llm_feed.py``).

MeraGPT's refusals come back as 424 (429 when it is at capacity, 404 for a
request it does not have) with ``detail = {code, message}``: a fixed sentence
per kind of failure, MeraGPT's own wording staying in the log. Never 401 or
502, which the web client reads as an expired session and a backend outage.
"""

from __future__ import annotations

import logging
from typing import Any

from app.api.deps import get_current_user, require_admin, require_ai_enabled
from app.api.v1 import integration_llm_feed as feed_routes
from app.api.v1.helpers import (can_manage, get_user_group_ids,
                                get_user_integration)
from app.api.v1.schemas.integration_llm_feed import (LinkProviderRequest,
                                                     ProviderModelsRequest)
from app.api.v1.schemas.meragpt import (ConsoleError, Model, ModelsResponse,
                                        OverviewResponse, RequestDetail)
from app.api.v1.schemas.settings import LLMProviderResponse
from app.core.database import get_db
from app.core.egress import EgressRoute, egress_route
from app.integrations.providers import meragpt as client
from app.models.integration import Integration
from app.models.user import User
from app.services.meragpt_llm_provider import FEED
from app.services.vault import reveal_field
from fastapi import (APIRouter, Depends, HTTPException, Request, Response,
                     status)
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

router = APIRouter()

_NOT_FOUND = "Integration not found"

_STATUS_BY_KIND = {
    "not_found": status.HTTP_404_NOT_FOUND,
    "rate_limited": status.HTTP_429_TOO_MANY_REQUESTS,
}


def _upstream_failure(exc: client.MeraGPTError) -> HTTPException:
    logger.info("MeraGPT console: %s (%s)", exc.kind, exc.detail[:300])
    return HTTPException(
        status_code=_STATUS_BY_KIND.get(exc.kind, status.HTTP_424_FAILED_DEPENDENCY),
        detail={"code": f"meragpt_{exc.kind}", "message": exc.public_message},
    )


async def _load(db: AsyncSession, user: User, integration_id: str) -> Integration:
    """The MeraGPT integration ``integration_id``, for a caller who manages it."""
    group_ids = await get_user_group_ids(db, user.id)
    integration = await get_user_integration(db, user.id, integration_id, group_ids, is_admin=user.is_admin)
    if integration.provider != client.PROVIDER:
        raise HTTPException(status_code=404, detail=_NOT_FOUND)
    if not can_manage(user, integration, group_ids):
        raise HTTPException(
            status_code=403,
            detail="Only the people who manage this integration can open its MeraGPT console.",
        )
    return integration


async def _route(db: AsyncSession, integration: Integration) -> EgressRoute | None:
    """The integration's relay route (``None``: direct): its calls leave the way the integration's own do."""
    from app.services.relays import integration_egress_route

    return await integration_egress_route(db, integration)


async def _api_key(integration: Integration) -> str | None:
    """The integration's API key, a vault reference resolved."""
    key = ((await reveal_field(integration, "api_key_enc")) or "").strip()
    return key or None


async def _require_api_key(integration: Integration) -> str:
    key = await _api_key(integration)
    if key is None:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "meragpt_api_key_missing",
                "message": "This integration has no MeraGPT API key. Add one in the Configuration tab.",
            },
        )
    return key


@router.get("/{integration_id}/meragpt/overview", response_model=OverviewResponse)
async def get_overview(
    integration_id: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    _ai_gate: None = Depends(require_ai_enabled),
) -> OverviewResponse:
    """Whether MeraGPT knows the API key (nothing spent), and the provider this integration feeds."""
    integration = await _load(db, user, integration_id)
    api_key = await _api_key(integration)
    key_valid: bool | None = None
    key_error: ConsoleError | None = None
    if api_key is not None:
        try:
            with egress_route(await _route(db, integration)):
                await client.check_key(api_key)
            key_valid = True
        except client.MeraGPTError as exc:
            logger.info("MeraGPT console: key check %s (%s)", exc.kind, exc.detail[:300])
            key_valid = False if exc.kind == "auth" else None
            key_error = ConsoleError(code=f"meragpt_{exc.kind}", message=exc.public_message)
    return OverviewResponse(
        **(await feed_routes.feed_status(db, FEED, integration, user)).model_dump(),
        has_api_key=api_key is not None,
        key_valid=key_valid,
        key_error=key_error,
    )


async def _models(db: AsyncSession, integration: Integration) -> list[dict[str, Any]]:
    try:
        with egress_route(await _route(db, integration)):
            return await client.list_models()
    except client.MeraGPTError as exc:
        raise _upstream_failure(exc) from exc


@router.get("/{integration_id}/meragpt/models", response_model=ModelsResponse)
async def list_models(
    integration_id: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    _ai_gate: None = Depends(require_ai_enabled),
) -> ModelsResponse:
    """MeraGPT's models: what each does, its kind (chat or decision), prices and context window."""
    integration = await _load(db, user, integration_id)
    return ModelsResponse(models=[Model(**m) for m in await _models(db, integration)])


@router.get("/{integration_id}/meragpt/requests/{request_id}", response_model=RequestDetail)
async def get_request(
    integration_id: str,
    request_id: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    _ai_gate: None = Depends(require_ai_enabled),
) -> RequestDetail:
    """One request the integration's key made: model, status, latency, tokens and cost (never its text)."""
    integration = await _load(db, user, integration_id)
    if not client.is_valid_request_id(request_id):
        raise HTTPException(status_code=404, detail={"code": "meragpt_not_found", "message": "No such request."})
    api_key = await _require_api_key(integration)
    try:
        with egress_route(await _route(db, integration)):
            detail = await client.get_request(api_key, request_id)
    except client.MeraGPTError as exc:
        raise _upstream_failure(exc) from exc
    return RequestDetail(**detail)


# ---------------------------------------------------------------------------
# Platform LLM provider (admin, company-managed integration)
# ---------------------------------------------------------------------------


def _catalog(db: AsyncSession, integration: Integration) -> feed_routes.CatalogLoader:
    """The available chat models: what a provider config offers is its chat catalog.

    A decision model (``decider-1``) has no chat form, and the offered models
    are where the chat default and a turn's model are picked from: it is never
    offered. The provider still serves it on System One, where the flow
    Classify node and the Decision Model setting find it through the
    provider's own listing (``MeraGPTProvider.list_decision_models``).
    """

    async def load() -> feed_routes.Catalog:
        return {
            m["id"]: {"context_length": m["context_window"]}
            for m in await _models(db, integration)
            if m["available"] and m["kind"] == "chat"
        }

    return load


@router.post(
    "/{integration_id}/meragpt/llm-provider",
    response_model=LLMProviderResponse,
    status_code=status.HTTP_201_CREATED,
)
async def link_provider(
    integration_id: str,
    body: LinkProviderRequest,
    request: Request,
    user: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
    _ai_gate: None = Depends(require_ai_enabled),
) -> LLMProviderResponse:
    """Create the platform MeraGPT provider from this integration's API key, or adopt one."""
    integration = await _load(db, user, integration_id)
    return await feed_routes.link(
        db, FEED, integration=integration, body=body, catalog=_catalog(db, integration), user=user, request=request
    )


@router.put(
    "/{integration_id}/meragpt/llm-provider/{config_id}/models",
    response_model=LLMProviderResponse,
)
async def update_provider_models(
    integration_id: str,
    config_id: str,
    body: ProviderModelsRequest,
    request: Request,
    user: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
    _ai_gate: None = Depends(require_ai_enabled),
) -> LLMProviderResponse:
    """The models the platform provider fed by this integration offers."""
    integration = await _load(db, user, integration_id)
    return await feed_routes.update_models(
        db, FEED, integration=integration, config_id=config_id, body=body,
        catalog=_catalog(db, integration), user=user, request=request,
    )  # fmt: skip


@router.delete(
    "/{integration_id}/meragpt/llm-provider/{config_id}",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def unlink_provider(
    integration_id: str,
    config_id: str,
    request: Request,
    user: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
    _ai_gate: None = Depends(require_ai_enabled),
) -> Response:
    """Stop feeding the provider from this integration; it keeps its key and models."""
    integration = await _load(db, user, integration_id)
    await feed_routes.unlink(db, integration=integration, config_id=config_id, user=user, request=request)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
