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

"""The profile of the Discord channel."""

from __future__ import annotations

from typing import Any

from app.channels.profile import ChannelProfile

#: What an administrator reads and fills in to connect the bot.
_BOT_FORM: dict[str, Any] = {
    "name": "Discord",
    "fields": ["api_key"],
    "extra_fields": {
        "public_key": ("Application public key (enables Ed25519 verification on the interactions endpoint)"),
    },
    "description": "Receive and reply to messages in Discord servers and DMs.",
    "webhook_path": "/api/channels/discord/interactions",
    "setup_guide": {
        "title": "Discord Bot Setup",
        "url": "https://discord.com/developers/applications",
        "steps": [
            "Go to discord.com/developers/applications and create a New Application.",
            "Go to 'Bot' and click 'Reset Token' to generate a new bot token. Copy it.",
            "Under 'Privileged Gateway Intents', enable 'Message Content Intent'.",
            "Go to 'OAuth2' → 'URL Generator'. Select the 'bot' scope.",
            "Select permissions: Send Messages, Read Message History, Add Reactions.",
            "Copy the generated URL and open it to invite the bot to your server.",
            "Paste the bot token below.",
        ],
        "permissions": [
            {
                "scope": "Send Messages",
                "description": "Send messages in text channels",
            },
            {
                "scope": "Read Message History",
                "description": "Read messages in channels",
            },
            {"scope": "Add Reactions", "description": "React to messages"},
            {
                "scope": "Message Content Intent",
                "description": "Read message content (privileged intent)",
            },
        ],
    },
}

ADAPTER = ChannelProfile(
    label="Discord",
    hears_shared_channels=True,
    bot_provider="discord_bot",
    flow_position=3,
    max_chars=2000,
    reply_rules="You are responding in Discord. Use Discord Markdown:\n"
    "- Bold: **bold**, Italic: *italic*, Underline: __text__\n"
    "- Strikethrough: ~~text~~\n"
    "- Code: `code` for inline, ```language\\ncode``` for blocks\n"
    "- Headings: # ## ###\n"
    "- Spoilers: ||text||\n"
    "- Blockquotes: > text or >>> multi-line\n"
    "- Keep messages under 2000 characters per message",
    notices={
        "discord_processing": {
            "en": "Processing your request...",
            "es": "Procesando su solicitud...",
            "fr": "Traitement de votre demande...",
            "ja": "リクエストを処理しています...",
        },
    },
    bot_form=_BOT_FORM,
    bot_form_rank=6,
    webhook_check_field="public_key",
)
