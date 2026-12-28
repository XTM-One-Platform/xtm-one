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

"""What the Teams bot's tools take."""

from __future__ import annotations

from typing import TYPE_CHECKING

from app.channels.base import teams_channel_component
from app.core.security import decrypt_value
from app.integrations.tool_build_adapter import ToolBuildAdapter
from app.services.vault import reveal_field, reveal_json_field

if TYPE_CHECKING:
    from app.models.channel_bot import ChannelBot


async def _bot_token(bot: ChannelBot) -> str | None:
    """``tenant_id||client_id||client_secret``."""
    app_id = decrypt_value(bot.client_id_enc) if bot.client_id_enc else ""
    app_secret = (await reveal_field(bot, "client_secret_enc")) or ""
    extra = await reveal_json_field(bot, "extra_config_enc") or {}
    tenant_id = extra.get("tenant_id", "")
    return f"{tenant_id}||{app_id}||{app_secret}" if app_id else None


ADAPTER = ToolBuildAdapter(bot_token=_bot_token, channel_component=teams_channel_component)
