# SPDX-License-Identifier: Apache-2.0

"""A platform LLM provider fed from an integration - the one linking mechanism.

Some integrations hold what a platform LLM provider runs on: an OpenRouter
account (``services/openrouter_llm_provider.py``), an Abliteration project
(``services/abliteration_llm_provider.py``), a MeraGPT account
(``services/meragpt_llm_provider.py``), an OVHcloud AI Endpoints key
(``services/ovhcloud_ai_endpoints_llm_provider.py``), an LM Studio server
(``services/lmstudio_llm_provider.py``). Their console creates
the provider from the integration, or adopts one already configured, then picks
the models it offers. The config records the integration
(``LLMProviderConfig.source_integration_id``, at most one config per
integration, held by a partial unique index) and each feed keeps it in step
through its own lifecycle hook.

A feed (:class:`IntegrationFeed`) says which integration provider feeds which
LLM provider, why an integration may not feed it, and what credential the
config stores. A feed whose config holds a copy of the integration's
credential keeps it in step with :func:`credential_follower`, its
``on_update`` lifecycle hook. Only a company-managed integration may feed the platform: the
provider is shared by every user, and a personal integration is its owner's.
Deleting the integration unlinks the config at the database level
(``ON DELETE SET NULL``). An env-seeded config is never adopted: the boot seed
re-applies its key from the environment.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.security import decrypt_stored_value, encrypt_value
from app.llm.model_limits import is_model_id, reported_context_window
from app.models.integration import Integration
from app.models.llm_config import LLMProviderConfig
from app.services.audit import log_audit
from app.services.llm_provider_deletion import lock_provider_configs
from app.services.vault import reference_problem

if TYPE_CHECKING:
    from fastapi import Request

    from app.api.v1.schemas.settings import LLMProviderResponse
    from app.integrations.lifecycle import IntegrationUpdate, UpdateHook
    from app.models.user import User

logger = logging.getLogger(__name__)


class LinkRefusedError(Exception):
    """A link the integration or the config does not allow; ``status`` is the HTTP answer."""

    def __init__(self, message: str, *, status: int = 409) -> None:
        super().__init__(message)
        self.message = message
        self.status = status


@dataclass(frozen=True)
class IntegrationFeed:
    """One integration provider feeding one platform LLM provider."""

    #: ``Integration.provider`` of the integrations that feed.
    integration_provider: str
    #: ``LLMProviderConfig.provider`` of the configs they feed.
    llm_provider: str
    #: The name people read (``OpenRouter``, ``LM Studio``).
    label: str
    #: Why the integration may not feed the provider (besides being of another
    #: provider or personal), or ``None``.
    refusal: Callable[[Integration], str | None]
    #: The credential the config stores, as stored (a vault reference stays one);
    #: raises :class:`LinkRefusedError` when the integration has none usable.
    stored_credential: Callable[[Integration], str]
    #: The environment variable an env-seeded config of this provider reads,
    #: for the message refusing to adopt one.
    env_variable: str | None = None
    #: The integration's credential as stored now, or ``None`` when it has
    #: none: the copy :func:`credential_follower` keeps the configs in step
    #: with. ``None`` for a feed whose config holds no copy (LM Studio).
    current_credential: Callable[[Integration], str | None] | None = None


def stored_api_key(integration: Integration) -> str:
    """The integration's API key as stored, for a config to hold the same: a vault reference stays one.

    The config resolves it where it is used, like any referenced key; a
    reference its provider no longer admits is refused here rather than on
    every call.
    """
    stored = current_api_key(integration)
    if stored is None:
        raise LinkRefusedError("The integration has no API key to feed the provider with.")
    if problem := reference_problem(stored):
        raise LinkRefusedError(f"The integration's API key cannot feed the provider: {problem}", status=422)
    return stored


def current_api_key(integration: Integration) -> str | None:
    """The integration's API key (``api_key_enc``) as stored, or ``None`` when it has none."""
    if not integration.api_key_enc:
        return None
    return decrypt_stored_value(integration.api_key_enc) or None


def link_refusal(feed: IntegrationFeed, integration: Integration) -> str | None:
    """Why ``integration`` may not feed ``feed``'s platform provider, or ``None``."""
    if integration.provider != feed.integration_provider:
        return f"Only {feed.label} integrations can feed the {feed.label} LLM provider."
    if not integration.is_company_managed:
        return (
            "Make this integration company-managed first: the platform LLM provider is "
            "shared by every user, so it is only fed by a company-managed integration."
        )
    return feed.refusal(integration)


def _require_linkable(feed: IntegrationFeed, integration: Integration) -> None:
    refusal = link_refusal(feed, integration)
    if refusal is not None:
        raise LinkRefusedError(refusal)


async def linked_configs(db: AsyncSession, integration_id: uuid.UUID) -> list[LLMProviderConfig]:
    """The provider configs ``integration_id`` feeds, oldest first."""
    rows = await db.execute(
        select(LLMProviderConfig)
        .where(LLMProviderConfig.source_integration_id == integration_id)
        .order_by(LLMProviderConfig.created_at, LLMProviderConfig.id)
    )
    return list(rows.scalars().all())


async def adoptable_configs(db: AsyncSession, feed: IntegrationFeed) -> list[LLMProviderConfig]:
    """The configs of ``feed``'s provider an integration may adopt: not env-seeded, not fed by another."""
    rows = await db.execute(
        select(LLMProviderConfig)
        .where(
            LLMProviderConfig.provider == feed.llm_provider,
            LLMProviderConfig.source_integration_id.is_(None),
            LLMProviderConfig.is_from_env.is_(False),
        )
        .order_by(LLMProviderConfig.created_at, LLMProviderConfig.id)
    )
    return list(rows.scalars().all())


#: The partial unique index that makes an integration feed one config at most.
_ONE_CONFIG_INDEX = "uq_llm_provider_configs_source_integration_id"


def _already_feeds(feed: IntegrationFeed) -> str:
    return "This integration already feeds a platform LLM provider: pick its models instead."


def _is_second_link(exc: IntegrityError) -> bool:
    return _ONE_CONFIG_INDEX in str(exc.orig)


async def create_linked_provider(
    db: AsyncSession,
    feed: IntegrationFeed,
    *,
    integration: Integration,
    user: User,
    request: Request | None,
    display_name: str | None,
    available_models: list[str],
    default_model: str | None,
    context_windows: dict[str, int] | None,
) -> LLMProviderResponse:
    """Create ``feed``'s platform provider from the integration. Commits."""
    from app.api.v1.schemas.settings import LLMProviderRequest
    from app.api.v1.settings import create_provider_config

    _require_linkable(feed, integration)
    if await linked_configs(db, integration.id):
        raise LinkRefusedError(_already_feeds(feed))
    try:
        return await create_provider_config(
            db,
            body=LLMProviderRequest(
                provider=feed.llm_provider,
                api_key=feed.stored_credential(integration),
                display_name=display_name or integration.name,
                default_model=default_model,
                available_models=available_models,
                context_windows=context_windows,
            ),
            user=user,
            request=request,
            source_integration_id=integration.id,
        )
    except IntegrityError as exc:
        # A concurrent create won between the check above and the insert.
        await db.rollback()
        if _is_second_link(exc):
            raise LinkRefusedError(_already_feeds(feed)) from exc
        raise


async def adopt_provider(
    db: AsyncSession,
    feed: IntegrationFeed,
    *,
    integration: Integration,
    config_id: uuid.UUID,
    user: User,
    request: Request | None,
) -> LLMProviderConfig:
    """Link an existing config of ``feed``'s provider to the integration and give it its credential.

    Replaces the credential the platform calls the provider with, so the caller
    commits and drops the provider cache after it.
    """
    from app.services.llm_provider_management import ensure_llm_provider_management_allowed

    _require_linkable(feed, integration)
    ensure_llm_provider_management_allowed()
    # A replaced key is a provider edit: serialized with deletions like one.
    await lock_provider_configs(db)
    config = (
        await db.execute(select(LLMProviderConfig).where(LLMProviderConfig.id == config_id))
    ).scalar_one_or_none()
    if config is None:
        raise LinkRefusedError("Provider config not found", status=404)
    if config.provider != feed.llm_provider:
        raise LinkRefusedError(f"Only {feed.label} providers can be fed by this integration.")
    if config.is_from_env:
        source = f" ({feed.env_variable})" if feed.env_variable else ""
        raise LinkRefusedError(
            f"This provider's key comes from the environment{source} "
            "and is re-applied on every restart, so it cannot be fed by an integration."
        )
    if config.source_integration_id is not None and config.source_integration_id != integration.id:
        raise LinkRefusedError("This provider is already fed by another integration.")
    if any(other.id != config.id for other in await linked_configs(db, integration.id)):
        raise LinkRefusedError(
            "This integration already feeds a platform LLM provider: unlink it first."
        )
    config.source_integration_id = integration.id
    config.api_key_enc = encrypt_value(feed.stored_credential(integration))
    try:
        await db.flush()
    except IntegrityError as exc:
        # A concurrent create or adoption won after the check above.
        await db.rollback()
        if _is_second_link(exc):
            raise LinkRefusedError(_already_feeds(feed)) from exc
        raise
    await log_audit(
        db,
        user=user,
        action="update",
        entity_type="llm_provider",
        entity_id=config.id,
        entity_name=config.display_name or config.provider,
        summary=f"Linked LLM provider '{config.provider}' to integration '{integration.name}' and replaced its API key",
        details={"source_integration_id": str(integration.id)},
        request=request,
    )
    return config


async def unlink_provider(
    db: AsyncSession,
    *,
    integration: Integration,
    config_id: uuid.UUID,
    user: User,
    request: Request | None,
) -> LLMProviderConfig:
    """Stop feeding a config from the integration. The config keeps its key and models."""
    config = (
        await db.execute(
            select(LLMProviderConfig).where(
                LLMProviderConfig.id == config_id,
                LLMProviderConfig.source_integration_id == integration.id,
            )
        )
    ).scalar_one_or_none()
    if config is None:
        raise LinkRefusedError("Provider config not found", status=404)
    config.source_integration_id = None
    await db.flush()
    await log_audit(
        db,
        user=user,
        action="update",
        entity_type="llm_provider",
        entity_id=config.id,
        entity_name=config.display_name or config.provider,
        summary=f"Unlinked LLM provider '{config.provider}' from integration '{integration.name}'",
        details={"source_integration_id": str(integration.id)},
        request=request,
    )
    return config


def merged_context_windows(
    current: dict[str, Any] | None,
    previous_models: Iterable[str],
    selected_models: Iterable[str],
    catalog: dict[str, dict[str, Any]],
) -> dict[str, int] | None:
    """The config's context windows once the newly selected models are added.

    A model newly enabled with no window of its own gets the catalog's
    ``context_length``: the provider's flat default (1M tokens) overstates
    most models, and an overstated window makes compaction fire too late. A
    window already set - by an admin or an earlier save - is kept as it is.
    ``None`` when there is nothing to store, so the caller leaves the field out.
    """
    # Keys and values bounded like an admin's (``is_model_id``,
    # ``reported_context_window``), so the update built from them always passes
    # the request's own validation, a map stored before it included.
    windows: dict[str, int] = {
        model: tokens
        for model, value in (current or {}).items()
        if is_model_id(model) and (tokens := reported_context_window(value))
    }
    before = set(previous_models)
    added = False
    for model in selected_models:
        if model in before or model in windows or not is_model_id(model):
            continue
        length = reported_context_window((catalog.get(model) or {}).get("context_length"))
        if length:
            windows[model] = length
            added = True
    if not added:
        return None
    return windows


def _holds_credential(config: LLMProviderConfig, credential: str) -> bool:
    """Whether ``config`` already stores ``credential`` (both compared as stored, a reference as one).

    A stored key that no longer decrypts (a rotated encryption key, a corrupted
    row) holds nothing usable: it is replaced like any other key, so the edit
    that repairs the link is never refused because of it.
    """
    try:
        return decrypt_stored_value(config.api_key_enc) == credential
    except Exception:
        logger.warning("LLM provider config %s: stored API key unreadable, replacing it", config.id)
        return False


def credential_follower(feed: IntegrationFeed) -> UpdateHook:
    """The ``on_update`` hook carrying an edit of a ``feed`` integration over to the configs it feeds.

    A replaced credential is copied into each of them (a vault reference as
    the reference, never resolved into the config); an integration that is no
    longer company-managed stops feeding them (its credential, and whoever may
    now edit it, are no longer the platform's to use) and they keep the
    credential they hold; one left without a credential leaves them theirs.
    """
    if feed.current_credential is None:
        raise ValueError(f"The {feed.label} feed holds no copy of the integration's credential.")
    current_credential = feed.current_credential

    async def on_update(db: AsyncSession, integration: Integration, update: IntegrationUpdate) -> None:
        configs = await linked_configs(db, integration.id)
        if not configs:
            return
        if not integration.is_company_managed:
            for config in configs:
                config.source_integration_id = None
            logger.warning(
                "%s integration %s is no longer company-managed: unlinked %d LLM "
                "provider config(s), which keep the credential they hold",
                feed.label,
                integration.id,
                len(configs),
            )
            return
        credential = current_credential(integration)
        if credential is None:
            logger.warning(
                "%s integration %s has no credential any more: the LLM provider keeps the one it holds",
                feed.label,
                integration.id,
            )
            return
        replaced = [config for config in configs if not _holds_credential(config, credential)]
        for config in replaced:
            config.api_key_enc = encrypt_value(credential)
            await log_audit(
                db,
                user=update.actor,
                action="update",
                entity_type="llm_provider",
                entity_id=config.id,
                entity_name=config.display_name or config.provider,
                summary=(
                    f"Replaced the API key of LLM provider '{config.provider}' with the new key "
                    f"of integration '{integration.name}'"
                ),
                details={"source_integration_id": str(integration.id)},
                request=update.request,
            )
        if replaced:
            update.after_commit.add(drop_provider_cache)

    return on_update


async def drop_provider_cache() -> None:
    """Drop the provider instances, after a commit that changed what they run on."""
    from app.llm.router import invalidate_provider_cache

    invalidate_provider_cache()
