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

"""What the generic layers read of a messaging channel, whichever vendor runs it.

A channel declares its facts in ``channels/profiles/<channel type>.py``; the
generic layers read them here and name no channel. Light on purpose: a profile
imports no adapter, no model and no service at module level, so any layer may
read it. A behaviour is a callable that imports what it needs when it is called.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from app.channels.types import ChannelType
from app.core.adapter_package import AdapterPackage


@dataclass(frozen=True)
class ChannelProfile:
    """The facts and behaviours of one messaging channel."""

    #: The channel's name, as a person reads it.
    label: str
    #: Its bot sits in shared channels and hears each of them, unless its receive channels say which.
    hears_shared_channels: bool
    #: The ``ChannelBot.provider`` of the bot that serves it.
    bot_provider: str
    #: The longest message its platform takes, in characters.
    max_chars: int
    #: The state of its real-time subscriptions, when its platform pushes messages through some.
    subscription_health: Callable[[], Awaitable[Any]] | None = None


_PROFILES = AdapterPackage("app.channels.profiles", ChannelProfile)


def channel_profile(channel: str | None) -> ChannelProfile | None:
    """The profile of *channel*, ``None`` when it is no messaging channel (the web chat)."""
    return _PROFILES.get(channel)


def channel_profiles() -> dict[str, ChannelProfile]:
    """Every messaging channel's profile, in the order of :class:`ChannelType`."""
    return {channel.value: profile for channel in ChannelType if (profile := _PROFILES.get(channel.value)) is not None}
