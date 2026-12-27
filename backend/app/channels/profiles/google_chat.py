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

from app.channels.profile import ChannelProfile

ADAPTER = ChannelProfile(
    label="Google Chat",
    bot_provider="googlechat_bot",
    decision_card_surface="google_chat_card",
    decision_link_surfaces=("google_chat",),
    flow_position=6,
    max_chars=4096,
)
