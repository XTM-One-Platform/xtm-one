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
from typing import TYPE_CHECKING

from app.channels.types import ChannelType
from app.core.adapter_package import AdapterPackage

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from app.models.agent import Agent
    from app.models.assignment import Assignment, AssignmentRun

#: ``(db, agent, message, run, assignment)``: sends a run's result to the person it is for,
#: and tells them on the web instead when the channel cannot.
RunNotifier = Callable[["AsyncSession", "Agent", str, "AssignmentRun", "Assignment"], Awaitable[None]]


@dataclass(frozen=True, kw_only=True)
class ChannelProfile:
    """The facts and behaviours of one messaging channel."""

    #: The channel's name, as a person reads it.
    label: str
    #: The ``ChannelBot.provider`` of the bot that serves it.
    bot_provider: str
    #: The surface an answer given on its decision card is recorded under, when it has such a card.
    decision_card_surface: str | None = None
    #: The surfaces of the links that answer a decision, when messages sent to it carry them.
    decision_link_surfaces: tuple[str, ...] = ()
    #: Its place among the channels a flow's Send message step offers.
    flow_position: int = 0
    #: Whether that step posts to it, given a thread id alone.
    flow_delivery: bool = False
    #: Sends an assignment's result; ``None``: a run is announced on the web only.
    notify_run: RunNotifier | None = None
    #: The longest message its platform takes, in characters.
    max_chars: int


_PROFILES = AdapterPackage("app.channels.profiles", ChannelProfile)


def channel_profile(channel: str | None) -> ChannelProfile | None:
    """The profile of *channel*, ``None`` when it is no messaging channel (the web chat)."""
    return _PROFILES.get(channel)


def channel_profiles() -> dict[str, ChannelProfile]:
    """Every messaging channel's profile, in the order of :class:`ChannelType`."""
    return {channel.value: profile for channel in ChannelType if (profile := _PROFILES.get(channel.value)) is not None}
