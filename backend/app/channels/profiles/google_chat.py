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

"""The profile of the Google Chat channel."""

from __future__ import annotations

from typing import Any

from app.channels.profile import ChannelProfile


async def _notify_run(*args: Any) -> None:
    from app.channels.google_chat_run_notice import notify_run

    await notify_run(*args)


#: What an administrator reads and fills in to connect the bot.
_BOT_FORM: dict[str, Any] = {
    "name": "Google Chat",
    "fields": ["api_key"],
    "extra_fields": {
        "project_number": ("Google Cloud project number (enables bearer JWT webhook verification)"),
    },
    "description": "Receive and reply to messages in Google Chat spaces and DMs.",
    "webhook_path": "/api/channels/googlechat/webhook",
    "setup_guide": {
        "title": "Google Chat Bot Setup",
        "url": "https://console.cloud.google.com/apis/api/chat.googleapis.com",
        "steps": [
            "In Google Cloud Console, enable the Google Chat API.",
            "Go to the Chat API configuration page.",
            "Under 'Configuration', set the App name and description.",
            "Set the connection settings to HTTPS endpoint URL.",
            "Set the URL to: {base_url}/api/channels/googlechat/webhook",
            "Create a service account (IAM → Service Accounts) and download the JSON key.",
            "Paste the full JSON key contents below as the API key.",
        ],
        "permissions": [
            {
                "scope": "Service Account JSON Key",
                "description": "The full JSON key file contents for the Chat bot's service account",
            },
        ],
    },
}

ADAPTER = ChannelProfile(
    label="Google Chat",
    hears_shared_channels=False,
    bot_provider="googlechat_bot",
    decision_card_surface="google_chat_card",
    decision_link_surfaces=("google_chat",),
    flow_position=6,
    notify_run=_notify_run,
    max_chars=4096,
    reply_rules="You are responding in Google Chat. Use simple formatting:\n"
    "- Bold: *bold*\n"
    "- Italic: _italic_\n"
    "- Strikethrough: ~text~\n"
    "- Code: `code` for inline, ```code``` for blocks\n"
    "- Links: [text](url) or raw URLs\n"
    "- Keep formatting simple — complex Markdown is not fully supported",
    bold="*",
    notices={
        "google_chat_added": {
            "en": "Hello! I'm ready to help.",
            "es": "¡Hola! Estoy listo para ayudar.",
            "fr": "Bonjour ! Je suis prêt à vous aider.",
            "ja": "こんにちは！お手伝いする準備ができています。",
        },
        "google_chat_not_configured": {
            "en": "Bot not configured. Please contact your admin.",
            "es": "El bot no está configurado. Póngase en contacto con su administrador.",
            "fr": "Bot non configuré. Veuillez contacter votre administrateur.",
            "ja": "ボットが設定されていません。管理者にお問い合わせください。",
        },
    },
    # A file a person uploaded; the prefix of every ``google.chat_media_url()``.
    redirecting_endpoints=("https://chat.googleapis.com/v1/media/",),
    bot_form=_BOT_FORM,
    bot_form_rank=5,
    webhook_check_field="project_number",
)
