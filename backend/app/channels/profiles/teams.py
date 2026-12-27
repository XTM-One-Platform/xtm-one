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

"""The profile of the Microsoft Teams channel."""

from __future__ import annotations

from typing import Any

from app.channels.profile import ChannelProfile


async def _subscription_health() -> Any:
    from app.channels.teams import graph_notification_health

    return await graph_notification_health()


ADAPTER = ChannelProfile(
    label="Microsoft Teams",
    hears_shared_channels=True,
    bot_provider="teams_bot",
    # The Bot Framework cap is ~28 KB of serialized payload BYTES, not
    # characters: non-ASCII text (accents, emoji, CJK) encodes to multiple
    # bytes each, so the character budget stays well below 28 000 to leave
    # headroom for the JSON envelope and multi-byte characters.
    max_chars=20000,
    subscription_health=_subscription_health,
)
