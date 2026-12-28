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

"""The profile of the WhatsApp channel."""

from __future__ import annotations

from typing import Any

from app.channels.profile import ChannelProfile


async def _notify_run(*args: Any) -> None:
    from app.channels.whatsapp_run_notice import notify_run

    await notify_run(*args)


#: What an administrator reads and fills in to connect the bot.
_BOT_FORM: dict[str, Any] = {
    "name": "WhatsApp",
    "fields": ["api_key"],
    "extra_fields": {
        "phone_number_id": "WhatsApp Business phone number ID",
        "verify_token": "Webhook verification token (you define this)",
        "app_secret": "Meta app secret (enables X-Hub-Signature-256 webhook verification)",
    },
    "description": "Send and receive WhatsApp messages via Meta Cloud API.",
    "webhook_path": "/api/channels/whatsapp/webhook",
    "setup_guide": {
        "title": "WhatsApp Business Cloud API Setup",
        "url": "https://developers.facebook.com/apps/",
        "steps": [
            "Go to developers.facebook.com > My Apps > Create App > Business type.",
            "Add the WhatsApp product to your app.",
            "Go to WhatsApp > API Setup. Copy the Phone Number ID and generate a permanent Access Token.",
            "Go to WhatsApp > Configuration > Webhook. Set the callback URL to: {base_url}/api/channels/whatsapp/webhook",
            "Choose a Verify Token (any string you define) and paste it in both Meta and the field below.",
            "Subscribe to the 'messages' webhook field.",
        ],
        "permissions": [
            {
                "scope": "whatsapp_business_messaging",
                "description": "Send and receive WhatsApp messages",
            },
            {
                "scope": "whatsapp_business_management",
                "description": "Manage phone numbers and templates",
            },
        ],
    },
}

ADAPTER = ChannelProfile(
    label="WhatsApp",
    hears_shared_channels=False,
    bot_provider="whatsapp_bot",
    decision_card_surface="whatsapp_card",
    flow_position=5,
    notify_run=_notify_run,
    max_chars=4096,
    reply_rules="You are responding in WhatsApp. Use WhatsApp formatting:\n"
    "- Bold: *bold*\n"
    "- Italic: _italic_\n"
    "- Strikethrough: ~text~\n"
    "- Monospace: ```text```\n"
    "- No headings, no links, no complex formatting\n"
    "- Keep messages concise — WhatsApp is a mobile-first platform\n"
    "- Use line breaks for readability",
    bold="*",
    bot_form=_BOT_FORM,
    bot_form_rank=3,
    webhook_check_field="app_secret",
)
