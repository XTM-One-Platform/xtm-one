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

from app.channels.profile import ChannelProfile

ADAPTER = ChannelProfile(
    label="Discord",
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
)
