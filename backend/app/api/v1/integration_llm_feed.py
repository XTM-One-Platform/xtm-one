# SPDX-License-Identifier: Apache-2.0

"""What the console routes of an integration that feeds a platform LLM provider do.

An integration whose account a platform LLM provider runs on (Abliteration,
MeraGPT, OVHcloud AI Endpoints) lets an admin create that provider from it, adopt one made in
Settings, pick the models it offers and unlink it. Each console declares its
own three routes (``POST .../llm-provider``, ``PUT .../llm-provider/{id}/models``,
``DELETE .../llm-provider/{id}``), loads the integration its own way (the
caller manages it) and hands over its feed and its catalog; this module does
the rest, the same way for every console:

* only an admin, from a company-managed integration the feed accepts
  (``link_refusal``, 409 otherwise);
* a model newly offered must be in the integration's catalog (422), a model
  offered before may be kept after its provider retired it;
* a newly offered model takes the catalog's context window when the config has
  none for it (``merged_context_windows``);
* the models are saved through the one Settings update path
  (``settings.update_provider_config``).

The linking is ``services/integration_llm_provider.py``. OpenRouter and LM
Studio keep routes of their own, written before this module, with their own
catalogs' id formats.
"""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable
from typing import Any

from app.api.v1.helpers import parse_path_id
from app.api.v1.schemas.integration_llm_feed import (FeedStatus,
                                                     LinkableProvider,
                                                     LinkProviderRequest,
                                                     ProviderModelsRequest)
from app.api.v1.schemas.settings import (LLMProviderResponse,
                                         LLMProviderUpdateRequest)
from app.models.integration import Integration
from app.models.llm_config import LLMProviderConfig
from app.models.user import User
from app.services import integration_llm_provider as feeds
from fastapi import HTTPException, Request, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

#: The integration's catalog, by model id: each entry may carry ``context_length``.
Catalog = dict[str, dict[str, Any]]
CatalogLoader = Callable[[], Awaitable[Catalog]]


def _serialize(config: LLMProviderConfig, user: User) -> LLMProviderResponse:
    """The config as Settings serves it (audience only for an admin)."""
    from app.api.v1.settings import _serialize_llm_provider_response

    return _serialize_llm_provider_response(config, with_audience=user.is_admin)


def _refused(exc: feeds.LinkRefusedError) -> HTTPException:
    return HTTPException(status_code=exc.status, detail=exc.message)


def _require_linkable(feed: feeds.IntegrationFeed, integration: Integration) -> None:
    refusal = feeds.link_refusal(feed, integration)
    if refusal is not None:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=refusal)


def _refuse_unknown_models(selected: list[str], catalog: Catalog, keep: set[str]) -> None:
    unknown = [m for m in selected if m not in catalog and m not in keep]
    if unknown:
        raise HTTPException(
            status_code=422,
            detail=f"Not in this integration's catalog: {', '.join(unknown[:10])}",
        )


async def feed_status(
    db: AsyncSession, feed: feeds.IntegrationFeed, integration: Integration, user: User
) -> FeedStatus:
    """The fields a console's overview adds: whether the viewer may link, and what is fed."""
    refusal = feeds.link_refusal(feed, integration)
    can_link = user.is_admin and refusal is None
    return FeedStatus(
        can_link_provider=can_link,
        link_refusal=refusal,
        llm_providers=[_serialize(c, user) for c in await feeds.linked_configs(db, integration.id)],
        adoptable_providers=[
            LinkableProvider(id=str(c.id), display_name=c.display_name, default_model=c.default_model)
            for c in await feeds.adoptable_configs(db, feed)
        ]
        if can_link
        else [],
    )


async def link(
    db: AsyncSession,
    feed: feeds.IntegrationFeed,
    *,
    integration: Integration,
    body: LinkProviderRequest,
    catalog: CatalogLoader,
    user: User,
    request: Request,
) -> LLMProviderResponse:
    """Create the platform provider from the integration, or adopt ``body.provider_config_id``. Commits."""
    _require_linkable(feed, integration)
    if body.provider_config_id is not None:
        try:
            config = await feeds.adopt_provider(
                db, feed, integration=integration, config_id=body.provider_config_id, user=user, request=request
            )
        except feeds.LinkRefusedError as exc:
            raise _refused(exc) from exc
        await db.commit()
        await feeds.drop_provider_cache()
        return _serialize(config, user)

    if not body.available_models:
        raise HTTPException(status_code=422, detail="Offer at least one model to create the provider.")
    models = await catalog()
    _refuse_unknown_models(body.available_models, models, keep=set())
    try:
        return await feeds.create_linked_provider(
            db,
            feed,
            integration=integration,
            user=user,
            request=request,
            display_name=body.display_name,
            available_models=body.available_models,
            default_model=body.default_model or body.available_models[0],
            context_windows=feeds.merged_context_windows(None, (), body.available_models, models),
        )
    except feeds.LinkRefusedError as exc:
        raise _refused(exc) from exc


async def _linked_config(db: AsyncSession, integration: Integration, config_id: str) -> LLMProviderConfig:
    parsed: uuid.UUID = parse_path_id(config_id, not_found_detail="Provider config not found")
    config = (
        await db.execute(
            select(LLMProviderConfig).where(
                LLMProviderConfig.id == parsed,
                LLMProviderConfig.source_integration_id == integration.id,
            )
        )
    ).scalar_one_or_none()
    if config is None:
        raise HTTPException(status_code=404, detail="Provider config not found")
    return config


async def update_models(
    db: AsyncSession,
    feed: feeds.IntegrationFeed,
    *,
    integration: Integration,
    config_id: str,
    body: ProviderModelsRequest,
    catalog: CatalogLoader,
    user: User,
    request: Request,
) -> LLMProviderResponse:
    """The models the provider fed by this integration offers, and its default. Commits."""
    from app.api.v1.settings import update_provider_config

    _require_linkable(feed, integration)
    config = await _linked_config(db, integration, config_id)
    previous = list(config.available_models or [])
    models = await catalog()
    # A model the provider retired since it was offered may be kept, never added.
    _refuse_unknown_models(body.available_models, models, keep=set(previous))
    windows = feeds.merged_context_windows(config.context_windows, previous, body.available_models, models)
    # The default follows the selection: kept while still offered, else the
    # first model offered - never a model the provider no longer lists.
    default_model = body.default_model or (
        config.default_model
        if config.default_model in body.available_models
        else (body.available_models[0] if body.available_models else None)
    )
    fields: dict[str, Any] = {"available_models": body.available_models, "default_model": default_model}
    if windows is not None:
        # Sent only when it changes: an update that names it replaces the whole map.
        fields["context_windows"] = windows
    update = LLMProviderUpdateRequest.model_validate(fields)
    return await update_provider_config(db, config_id=config.id, body=update, user=user, request=request)


async def unlink(db: AsyncSession, *, integration: Integration, config_id: str, user: User, request: Request) -> None:
    """Stop feeding the provider from this integration; it keeps its key and models. Commits."""
    parsed = parse_path_id(config_id, not_found_detail="Provider config not found")
    try:
        await feeds.unlink_provider(db, integration=integration, config_id=parsed, user=user, request=request)
    except feeds.LinkRefusedError as exc:
        raise _refused(exc) from exc
    await db.commit()
