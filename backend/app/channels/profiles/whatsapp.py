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


ADAPTER = ChannelProfile(
    label="WhatsApp",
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
)
