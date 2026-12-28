# Copyright (c) 2025-2026 Filigran SAS
#
# This file is part of the XTM One Enterprise Edition ("EE") and is
# licensed under the XTM One Enterprise Edition License (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://github.com/XTM-One-Platform/xtm-one/blob/main/LICENSE
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.

"""Channel bot CRUD — standalone entity for messaging platform bots."""

import json
import logging
import time
from collections.abc import Mapping
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_user, get_db, require_agentic_ai, require_ai_enabled
from app.api.v1.helpers import (
    ENTITY_LIST_SCOPE_DESCRIPTION,
    EntityListScope,
    get_user_channel_bot,
    get_user_group_ids,
    list_scope_admin_bypass,
    resolve_owner_names,
    user_visible_query,
)
from app.api.v1.schemas.channel_bot import (
    ChannelBotCatalogItem,
    ChannelBotResponse,
    CreateChannelBotRequest,
    UpdateChannelBotRequest,
)
from app.api.v1.schemas.integration import (
    ProviderTool,
    SetupGuide,
    SetupGuidePermission,
)
from app.api.v1.schemas.vault_references import attach_vault_failures, vault_status
from app.channels.profile import channel_profiles
from app.core.config import settings
from app.core.security import decrypt_json, encrypt_value
from app.core.utils import format_exception_message
from app.models.channel_bot import ChannelBot
from app.models.user import User
from app.services.audit import log_audit
from app.services.branding import get_cached_branding
from app.services.tool_classification import effects_of
from app.services.vault import VaultPrincipal
from app.services.vault.store import principal_from

logger = logging.getLogger(__name__)

router = APIRouter()


# ---------------------------------------------------------------------------
# Catalog
# ---------------------------------------------------------------------------

CHANNEL_BOT_CATALOG: dict[str, Mapping[str, Any]] = {
    profile.bot_provider: profile.bot_form
    for profile in sorted(channel_profiles().values(), key=lambda profile: profile.bot_form_rank)
}

_VALID_PROVIDERS = set(CHANNEL_BOT_CATALOG.keys())

#: The profile of the channel each bot provider serves.
_PROFILES_BY_BOT = {profile.bot_provider: profile for profile in channel_profiles().values()}


def _build_catalog_tools() -> dict[str, list[ProviderTool]]:
    """Build tool metadata from provider tool builders for channel bot providers."""
    from app.api.v1.integration_catalog import build_dummy_token
    from app.services.integration_tools import CHANNEL_BOT_TOOLS
    from app.tools.base import CallableToolExecutor

    result: dict[str, list[ProviderTool]] = {}
    for provider in _VALID_PROVIDERS:
        builder = CHANNEL_BOT_TOOLS.get(provider)
        if not builder:
            continue
        dummy_token = build_dummy_token(provider)
        dummy_exec = CallableToolExecutor()
        try:
            defs = builder(dummy_token, dummy_exec, refresh_fn=lambda: None)
            result[provider] = [
                ProviderTool(
                    name=d.name,
                    description=d.description,
                    tool_type=effects_of(d).access,
                )
                for d in defs
            ]
        except Exception:
            logger.debug("Failed to build catalog tools for provider %s", provider, exc_info=True)
    return result


@router.get("/catalog", response_model=list[ChannelBotCatalogItem])
async def list_channel_bot_catalog(
    _user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """List available channel bot provider types."""
    # Resolve ``{base_url}`` and ``{APP_NAME}`` placeholders against the
    # current branding (DB > env > mode-default, via ``get_cached_branding``)
    # so the setup-guide copy and the Teams manifest example match the
    # current deployment branding.
    actual_base_url = settings.base_url.rstrip("/")
    app_name = get_cached_branding().name
    # ``manifest_example`` is JSON; an admin-customised ``platform_name``
    # could contain characters that are valid in plain text but invalid
    # inside a JSON string literal (``"`` / ``\`` / control chars).
    # ``json.dumps`` produces a JSON-quoted string; stripping the
    # surrounding quotes yields a fragment that can be substituted into
    # the existing ``"... {APP_NAME} ..."`` JSON literal without
    # breaking the template.
    app_name_json_escaped = json.dumps(app_name)[1:-1]

    provider_tools = _build_catalog_tools()

    items = []
    for key, val in CHANNEL_BOT_CATALOG.items():
        guide_data = val.get("setup_guide")
        guide = None
        if guide_data:
            resolved_steps = [
                step.replace("{base_url}", actual_base_url).replace("{APP_NAME}", app_name)
                for step in guide_data.get("steps", [])
            ]
            manifest_example = guide_data.get("manifest_example")
            if manifest_example:
                manifest_example = manifest_example.replace("{base_url}", actual_base_url).replace(
                    "{APP_NAME}", app_name_json_escaped
                )
            guide = SetupGuide(
                title=guide_data["title"],
                url=guide_data.get("url"),
                steps=resolved_steps,
                permissions=[SetupGuidePermission(**p) for p in guide_data.get("permissions", [])],
                # Without this line the manifest_example sat in the
                # catalog dict but never reached the UI dialog that
                # offers a copy-pasteable manifest template (the schema
                # has supported the field for a while).
                manifest_example=manifest_example,
                open_source=guide_data.get("open_source"),
            )
        items.append(
            ChannelBotCatalogItem(
                provider=key,
                name=val["name"],
                fields=val["fields"],
                extra_fields=val.get("extra_fields"),
                description=val.get("description"),
                available_tools=provider_tools.get(key, []),
                webhook_path=val.get("webhook_path"),
                setup_guide=guide,
            )
        )
    return items


# ---------------------------------------------------------------------------
# List
# ---------------------------------------------------------------------------


@router.get("", response_model=list[ChannelBotResponse])
async def list_channel_bots(
    scope: EntityListScope = Query("visible", description=ENTITY_LIST_SCOPE_DESCRIPTION),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """List all channel bots visible to the current user.

    ``scope=all`` lists every bot for an admin (what a detail page links to).
    """
    user_group_ids = await get_user_group_ids(db, user.id)
    result = await db.execute(
        user_visible_query(ChannelBot, user.id, user_group_ids, is_admin=list_scope_admin_bypass(scope, user))
    )
    bots = result.scalars().all()
    names = await resolve_owner_names(db, bots)
    # A bot's secrets are an administrator's to edit: only they get the readable locations.
    viewer = principal_from(user) if user.is_admin else None
    responses = [_to_response(r, owner_name=names.get(str(r.user_id)), vault_viewer=viewer) for r in bots]
    await attach_vault_failures(responses, ChannelBot.__tablename__)
    return responses


# ---------------------------------------------------------------------------
# Create
# ---------------------------------------------------------------------------


@router.post("", response_model=ChannelBotResponse, status_code=status.HTTP_201_CREATED)
async def create_channel_bot(
    body: CreateChannelBotRequest,
    request: Request,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    _agentic_gate: None = Depends(require_agentic_ai),
):
    """Create a new channel bot."""
    if body.provider not in _VALID_PROVIDERS:
        raise HTTPException(status_code=400, detail=f"Unknown channel bot provider: {body.provider}")

    # Channel bots are always company-managed (platform-wide resources) — admin only.
    if not user.is_admin:
        raise HTTPException(status_code=403, detail="Only admins can create channel bots")

    bot = ChannelBot(
        provider=body.provider,
        name=body.name,
        is_company_managed=True,
        # Owner is always set (the creating admin); visibility is driven by
        # is_company_managed, not by a NULL user_id.
        user_id=user.id,
        allow_anonymous=body.allow_anonymous,
        allow_private=body.allow_private,
        only_mention=body.only_mention,
        requires_approval=body.requires_approval,
        status="disconnected",
    )

    # Encrypt credentials
    if body.api_key:
        bot.api_key_enc = encrypt_value(body.api_key)
    if body.client_id:
        bot.client_id_enc = encrypt_value(body.client_id)
    if body.client_secret:
        bot.client_secret_enc = encrypt_value(body.client_secret)
    if body.extra_config:
        bot.extra_config_enc = encrypt_value(json.dumps(body.extra_config))

    # Mark as connected if credentials are provided
    if bot.api_key_enc or bot.client_id_enc:
        bot.status = "connected"

    if body.allowed_receive_channels is not None:
        bot.allowed_receive_channels = body.allowed_receive_channels or None
    if body.allowed_publish_channels is not None:
        bot.allowed_publish_channels = body.allowed_publish_channels or None

    db.add(bot)
    await db.flush()
    await log_audit(
        db,
        user=user,
        action="create",
        entity_type="channel_bot",
        entity_id=bot.id,
        entity_name=bot.name,
        summary=f"Created channel bot '{bot.name}' ({bot.provider})",
        details={
            "provider": bot.provider,
            "is_company_managed": bot.is_company_managed,
            "allow_anonymous": bot.allow_anonymous,
            "allow_private": bot.allow_private,
            "only_mention": bot.only_mention,
            "requires_approval": bot.requires_approval,
        },
        request=request,
    )
    # Commit before answering: the get_db teardown only commits after the response is sent.
    await db.commit()
    return _to_response(bot)


# ---------------------------------------------------------------------------
# Update
# ---------------------------------------------------------------------------


#: The settings an update's audit entry names when they change; credentials are named apart.
_AUDITED_SETTINGS = (
    "name",
    "allow_anonymous",
    "allow_private",
    "only_mention",
    "requires_approval",
    "allowed_receive_channels",
    "allowed_publish_channels",
)


@router.put("/{bot_id}", response_model=ChannelBotResponse)
async def update_channel_bot(
    bot_id: str,
    body: UpdateChannelBotRequest,
    request: Request,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    _ai_gate: None = Depends(require_ai_enabled),
):
    """Update a channel bot's credentials or whitelists.

    A field left out keeps what is stored. The audit entry names the fields that
    changed, never a value.
    """
    bot = await get_user_channel_bot(db, user.id, bot_id, is_admin=user.is_admin)
    # Channel bots are always company-managed — admin only.
    if not user.is_admin:
        raise HTTPException(status_code=403, detail="Only admins can update channel bots")

    settings_before = {name: getattr(bot, name) for name in _AUDITED_SETTINGS}
    changed: list[str] = []
    removed: list[str] = []
    for field in ("api_key", "client_id", "client_secret"):
        if value := getattr(body, field):
            changed.append(field)
        elif value is not None and getattr(bot, f"{field}_enc"):
            removed.append(field)

    if body.name is not None:
        bot.name = body.name
    if body.api_key is not None:
        bot.api_key_enc = encrypt_value(body.api_key) if body.api_key else None
    if body.client_id is not None:
        bot.client_id_enc = encrypt_value(body.client_id) if body.client_id else None
    if body.client_secret is not None:
        bot.client_secret_enc = encrypt_value(body.client_secret) if body.client_secret else None
    if body.api_key is not None or body.client_id is not None or body.client_secret is not None:
        # Recompute connection status from credential presence — previously
        # only an api_key update marked the bot connected (a Teams bot given
        # client credentials via update stayed "disconnected" forever, so
        # every adapter/tool gate on status == "connected" ignored it), and
        # clearing the api_key left a credential-less bot "connected".
        bot.status = "connected" if (bot.api_key_enc or bot.client_id_enc) else "disconnected"
    if body.extra_config is not None:
        # Merge posted keys into the existing config instead of replacing
        # the whole dict — the edit form cannot prefill encrypted values,
        # so a partial edit (e.g. changing only a WhatsApp verify_token)
        # previously wiped every other key (phone_number_id, tenant_id, …).
        # An explicit empty-string value removes that key.
        stored = decrypt_json(bot.extra_config_enc)
        existing = stored if isinstance(stored, dict) else {}
        merged = {**existing, **body.extra_config}
        merged = {k: v for k, v in merged.items() if v != ""}
        changed += sorted(k for k, v in merged.items() if v != existing.get(k))
        removed += sorted(existing.keys() - merged.keys())
        bot.extra_config_enc = encrypt_value(json.dumps(merged)) if merged else None
    if body.allow_anonymous is not None:
        bot.allow_anonymous = body.allow_anonymous
    if body.allow_private is not None:
        bot.allow_private = body.allow_private
    if body.only_mention is not None:
        bot.only_mention = body.only_mention
    if body.requires_approval is not None:
        bot.requires_approval = body.requires_approval
    if body.allowed_receive_channels is not None:
        bot.allowed_receive_channels = body.allowed_receive_channels or None
    if body.allowed_publish_channels is not None:
        bot.allowed_publish_channels = body.allowed_publish_channels or None

    # Channel bots are always company-managed — ignore any toggle attempt.
    # Ensure consistency in case of stale data. The owner is always preserved
    # (visibility is driven by is_company_managed); backfill legacy rows.
    bot.is_company_managed = True
    if bot.user_id is None:
        bot.user_id = user.id
    changed += [name for name, before in settings_before.items() if getattr(bot, name) != before]

    await db.flush()
    await log_audit(
        db,
        user=user,
        action="update",
        entity_type="channel_bot",
        entity_id=bot.id,
        entity_name=bot.name,
        summary=f"Updated channel bot '{bot.name}'",
        details={
            "provider": bot.provider,
            "is_company_managed": bot.is_company_managed,
            "allow_anonymous": bot.allow_anonymous,
            "allow_private": bot.allow_private,
            "only_mention": bot.only_mention,
            "requires_approval": bot.requires_approval,
            # Names only, never a value.
            "changed_fields": changed,
            "removed_fields": removed,
        },
        request=request,
    )
    # Commit before answering: the get_db teardown only commits after the response is sent.
    await db.commit()
    return _to_response(bot)


# ---------------------------------------------------------------------------
# Delete
# ---------------------------------------------------------------------------


@router.delete("/{bot_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_channel_bot(
    bot_id: str,
    request: Request,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    _ai_gate: None = Depends(require_ai_enabled),
):
    """Delete a channel bot.

    Also cleans up agent ``channel_config`` entries that reference this bot
    so no stale routing data remains.
    """
    from sqlalchemy import Text as SAText
    from sqlalchemy import cast as sql_cast
    from sqlalchemy import select as sql_select

    from app.models.agent import Agent

    bot = await get_user_channel_bot(db, user.id, bot_id, is_admin=user.is_admin)
    # Channel bots are always company-managed — admin only.
    if not user.is_admin:
        raise HTTPException(status_code=403, detail="Only admins can delete channel bots")

    # Clean up agent channel_config entries referencing this bot. Pre-filter by
    # a text ``contains`` so only agents that actually reference this bot are
    # loaded (the exact per-channel check below stays authoritative).
    bot_id_str = str(bot.id)
    agents_result = await db.execute(
        sql_select(Agent).where(
            Agent.channel_config.isnot(None),
            sql_cast(Agent.channel_config, SAText).contains(bot_id_str),
        )
    )
    for agent in agents_result.scalars().all():
        if not agent.channel_config:
            continue
        new_config = {}
        changed = False
        for ch_type, ch_cfg in agent.channel_config.items():
            if ch_cfg.get("channel_bot_id") == bot_id_str:
                changed = True  # drop this entry
            else:
                new_config[ch_type] = ch_cfg
        if changed:
            agent.channel_config = new_config if new_config else None
            # Re-derive available_channel_types to stay consistent
            types = []
            if agent.available_channel_types is None or "web" in (agent.available_channel_types or []):
                types.append("web")
            if agent.channel_config:
                for ch_type, ch_cfg in agent.channel_config.items():
                    if ch_cfg.get("receive_enabled"):
                        types.append(ch_type)
            agent.available_channel_types = types

    await log_audit(
        db,
        user=user,
        action="delete",
        entity_type="channel_bot",
        entity_id=bot.id,
        entity_name=bot.name,
        summary=f"Deleted channel bot '{bot.name}'",
        details={
            "provider": bot.provider,
            "is_company_managed": bot.is_company_managed,
        },
        request=request,
    )
    await db.delete(bot)
    # Commit before answering: the get_db teardown only commits after the response is sent.
    await db.commit()


# ---------------------------------------------------------------------------
# Tools
# ---------------------------------------------------------------------------


@router.get("/{bot_id}/tools")
async def list_channel_bot_tools(
    bot_id: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """List available tools for a channel bot."""
    bot = await get_user_channel_bot(db, user.id, bot_id, is_admin=user.is_admin)

    from app.api.v1.integration_catalog import build_dummy_token
    from app.services.integration_tools import CHANNEL_BOT_TOOLS as _BUILDERS
    from app.tools.base import CallableToolExecutor

    builder = _BUILDERS.get(bot.provider)
    if not builder:
        return {"tools": []}

    dummy_token = build_dummy_token(bot.provider)
    dummy_exec = CallableToolExecutor()
    try:
        defs = builder(dummy_token, dummy_exec, refresh_fn=lambda: None)
    except Exception:
        logger.debug(
            "Failed to build tools for channel bot %s (%s)",
            bot.id,
            bot.provider,
            exc_info=True,
        )
        return {"tools": []}

    return {
        "tools": [
            {
                "name": d.name,
                "description": d.description,
                "input_schema": d.input_schema,
            }
            for d in defs
        ]
    }


@router.post("/{bot_id}/test-tool")
async def test_channel_bot_tool(
    bot_id: str,
    body: dict,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    _ai_gate: None = Depends(require_ai_enabled),
):
    """Test a single channel bot tool by executing it with provided arguments."""
    if not user.is_admin:
        raise HTTPException(status_code=403, detail="Only admins can test channel bot tools")
    bot = await get_user_channel_bot(db, user.id, bot_id, is_admin=user.is_admin)

    tool_name: str = body.get("tool_name", "")
    arguments: dict = body.get("arguments", {})

    if not tool_name:
        return {"status": "error", "message": "tool_name is required"}

    if bot.status != "connected":
        return {"status": "error", "message": "Channel bot is not connected"}

    from app.services.integration_tools import BindingBasis, ToolBindings, build_integration_tools
    from app.tools.base import ToolCall

    # Build tools using the bot's credentials via the integration tools system.
    # The build_integration_tools function accepts provider→id bindings and
    # internally resolves credentials. For channel bots, we pass the bot ID.
    bindings = {bot.provider: str(bot.id)}
    try:
        defs, executor = await build_integration_tools(
            db,
            ToolBindings(bindings, basis=BindingBasis.CALLER_CHECKED, reason="the route's channel bot access check"),
            context={"source": "channel_bot_tool_test", "bot": bot.name},
            channel_bot_mode=True,
        )
    except Exception as exc:
        logger.error("Failed to build channel bot tools: %s", format_exception_message(exc), exc_info=True)
        return {
            "status": "error",
            "message": "Failed to build tools. Check the bot connection and configuration.",
        }

    if tool_name not in executor.tool_names:
        available = [d.name for d in defs]
        return {
            "status": "error",
            "message": f"Tool '{tool_name}' not found. Available: {available}",
        }

    call = ToolCall(id="test", name=tool_name, arguments=arguments)
    start = time.monotonic()
    try:
        result = await executor.execute_tool(call)
        duration_ms = int((time.monotonic() - start) * 1000)
        if result.is_error:
            return {
                "status": "error",
                "message": result.content,
                "duration_ms": duration_ms,
            }
        return {"status": "ok", "output": result.content, "duration_ms": duration_ms}
    except Exception as exc:
        duration_ms = int((time.monotonic() - start) * 1000)
        logger.error("Channel bot tool execution failed: %s", format_exception_message(exc), exc_info=True)
        return {
            "status": "error",
            "message": "Tool execution failed. Check the bot connection.",
            "duration_ms": duration_ms,
        }


# ---------------------------------------------------------------------------
# List available channels from the messaging platform
# ---------------------------------------------------------------------------


@router.get("/{bot_id}/channels")
async def list_channel_bot_channels(
    bot_id: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """List all available channels from the messaging platform.

    Uses the bot's stored credentials to query the platform API and return
    a flat list of ``{id, name, group}`` objects (same shape as
    ``AllowedChannel``); an empty list when the platform lists none.
    """
    bot = await get_user_channel_bot(db, user.id, bot_id, is_admin=user.is_admin)

    if bot.status != "connected":
        raise HTTPException(status_code=400, detail="Channel bot is not connected")

    try:
        channels = await _list_platform_channels(bot)
    except Exception as exc:
        logger.warning("Failed to list channels for bot %s: %s", bot.name, format_exception_message(exc))
        raise HTTPException(
            status_code=502,
            detail=f"Failed to fetch channels from {bot.provider}: {exc}",
        ) from exc

    return {"channels": channels}


async def _list_platform_channels(bot: ChannelBot) -> list[dict]:
    """Fetch all channels from the bot's messaging platform.

    A bot whose platform lists none answers an empty list: its whitelist
    picker takes ids by hand.
    """
    profile = _PROFILES_BY_BOT.get(bot.provider)
    if profile is None or profile.list_channels is None:
        return []
    return await profile.list_channels(bot)


def _stored_extra_keys(bot: ChannelBot) -> list[str]:
    """The extra-config keys *bot* holds a value for: names only, none when the config is unreadable."""
    try:
        stored = decrypt_json(bot.extra_config_enc)
    except Exception:
        logger.warning("The extra config of channel bot %s cannot be read", bot.id)
        return []
    if not isinstance(stored, dict):
        return []
    return sorted(key for key, value in stored.items() if value not in (None, ""))


def _to_response(
    bot: ChannelBot, *, owner_name: str | None = None, vault_viewer: VaultPrincipal | None = None
) -> ChannelBotResponse:
    return ChannelBotResponse(
        id=str(bot.id),
        user_id=str(bot.user_id) if bot.user_id else None,
        owner_name=owner_name,
        is_company_managed=bot.is_company_managed,
        provider=bot.provider,
        name=bot.name,
        status=bot.status,
        has_api_key=bool(bot.api_key_enc),
        has_client_id=bool(bot.client_id_enc),
        has_client_secret=bool(bot.client_secret_enc),
        has_extra_config=bool(bot.extra_config_enc),
        stored_extra_keys=_stored_extra_keys(bot),
        allow_anonymous=bot.allow_anonymous,
        allow_private=bot.allow_private,
        only_mention=bot.only_mention,
        requires_approval=bot.requires_approval,
        allowed_receive_channels=bot.allowed_receive_channels,
        allowed_publish_channels=bot.allowed_publish_channels,
        vault_secrets=vault_status(bot, vault_viewer),
        created_at=bot.created_at.isoformat() if bot.created_at else "",
        updated_at=bot.updated_at.isoformat() if bot.updated_at else "",
    )
