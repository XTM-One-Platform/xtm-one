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

"""The profile of the Telegram channel."""

from __future__ import annotations

from typing import Any

from app.channels.profile import ChannelProfile

#: What an administrator reads and fills in to connect the bot.
_BOT_FORM: dict[str, Any] = {
    "name": "Telegram",
    "fields": ["api_key"],
    "extra_fields": {
        "webhook_secret_token": (
            "Webhook secret token (you define this; pass the same value as secret_token to setWebhook)"
        ),
    },
    "description": "Send and receive Telegram messages via Bot API.",
    "webhook_path": "/api/channels/telegram/webhook",
    "setup_guide": {
        "title": "Telegram Bot Setup",
        "url": "https://core.telegram.org/bots#botfather",
        "steps": [
            "Open Telegram and message @BotFather.",
            "Send /newbot and follow the prompts to create a new bot.",
            "Copy the bot token (e.g. 123456:ABC-DEF...).",
            "Paste the token below.",
            "Set the webhook by running: curl -X POST 'https://api.telegram.org/bot<YOUR_TOKEN>/setWebhook' -d 'url={base_url}/api/channels/telegram/webhook'",
            "Send a message to your bot to test the connection.",
        ],
        "permissions": [
            {
                "scope": "Bot Token",
                "description": "The token provided by @BotFather for your bot",
            },
        ],
    },
}

ADAPTER = ChannelProfile(
    label="Telegram",
    hears_shared_channels=False,
    bot_provider="telegram_bot",
    flow_position=4,
    max_chars=4096,
    reply_rules="You are responding in Telegram. Use Telegram MarkdownV2 formatting:\n"
    "- Bold: *bold*\n"
    "- Italic: _italic_\n"
    "- Underline: __underline__\n"
    "- Strikethrough: ~text~\n"
    "- Code: `code` for inline, ```code``` for blocks\n"
    "- Links: [text](url)\n"
    "- Keep messages concise",
    bold="*",
    bot_form=_BOT_FORM,
    bot_form_rank=4,
    webhook_check_field="webhook_secret_token",
)
