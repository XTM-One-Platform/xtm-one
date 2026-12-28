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

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from app.channels.types import ChannelType
from app.core.adapter_package import AdapterPackage

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from app.channels.base import InboundMessage, OutboundMessage
    from app.models.agent import Agent
    from app.models.assignment import Assignment, AssignmentRun
    from app.models.channel_bot import ChannelBot


def _never(_value: Any) -> bool:
    return False


@dataclass(frozen=True)
class DirectContinuation:
    """How a conversation started elsewhere goes on in a person's direct messages with the bot."""

    #: The channel in a list of channels ("Slack or Teams").
    short_label: str
    #: How the thread id of a direct message starts; the one of a group thread never does.
    thread_prefix: str
    #: The notice telling the person how to go on there (a key of ``channel_notices.NOTICES``).
    where_notice: str
    #: Posts a text in the direct messages of the person with this email and
    #: answers the thread id of their reply; raises ``ChannelContinuationError``.
    open_thread: Callable[[str, str], Awaitable[str]]
    #: Tells the sender of a queued message something, on its thread. Falsy when it was not posted.
    post_queued_notice: Callable[[InboundMessage, str], Awaitable[object]]
    #: Answers a queued message as one just received.
    run_queued_message: Callable[[InboundMessage], Awaitable[None]]
    #: The one chat a person has with the bot (its ``conversation_id``), where
    #: the bot writes only once the person wrote to it, ``None`` when it is not
    #: known. Unset: the bot opens the thread itself.
    personal_chat: Callable[[str], Awaitable[dict[str, Any] | None]] | None = None
    #: The reason the API gives when that chat is not known.
    chat_unknown_reason: str = ""


#: ``(db, agent, message, run, assignment)``: sends a run's result to the person it is for,
#: and tells them on the web instead when the channel cannot.
RunNotifier = Callable[["AsyncSession", "Agent", str, "AssignmentRun", "Assignment"], Awaitable[None]]


@dataclass(frozen=True, kw_only=True)
class ChannelProfile:
    """The facts and behaviours of one messaging channel."""

    #: The channel's name, as a person reads it.
    label: str
    #: Its bot sits in shared channels and hears each of them, unless its receive channels say which.
    hears_shared_channels: bool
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
    #: The markup rules an agent answering on the channel is told; empty: it
    #: answers in its own output format.
    reply_rules: str = ""
    #: The markup of a stored reply written under those rules, when the web
    #: must convert it (``output_format.CONTENT_FORMAT_META_KEY``).
    reply_markup: str | None = None
    #: What surrounds a bold text.
    bold: str = "**"
    #: The channel's own notices, by key then language (``channel_notices.NOTICES``).
    notices: Mapping[str, dict[str, str]] = field(default_factory=dict)
    #: Set when a conversation goes on between the web and this channel.
    continuation: DirectContinuation | None = None
    #: Whether a message, by its metadata, belongs to a channel thread: people
    #: the platform does not store write there, so its context is read again
    #: from the channel on every message.
    in_channel_thread: Callable[[Mapping[str, Any]], bool] = _never
    #: What the id of one thread of a channel contains and the id of the whole channel does not.
    thread_id_marker: str = ""
    #: Reads what was said before the bot was asked.
    prior_context: Callable[[InboundMessage], Awaitable[str | None]] | None = None
    #: Posts a message nobody asked for on a stored thread (the outcome of a background task).
    send_proactive: Callable[[OutboundMessage], Awaitable[None]] | None = None
    #: The content endpoints whose redirect a file download follows, as URL prefixes.
    redirecting_endpoints: tuple[str, ...] = ()
    #: Repairs what the channel keeps open at its platform, every hour and after
    #: a restart. Answers how many actions it took.
    upkeep: Callable[[], Awaitable[int]] | None = None
    #: What an administrator reads and fills in to connect the bot: an entry of
    #: ``channel_bots.CHANNEL_BOT_CATALOG``.
    bot_form: Mapping[str, Any] = field(default_factory=dict)
    #: Where the bot stands in the list an administrator picks from.
    bot_form_rank: int = 0
    #: The field of the bot its webhook proves the caller with: left empty, the webhook
    #: accepts every call. Unset: it refuses every call it cannot prove.
    webhook_check_field: str = ""
    #: The channels the bot can see (``{id, name, group}``). Unset: the
    #: platform lists none, and the whitelist picker takes ids by hand.
    list_channels: Callable[[ChannelBot], Awaitable[list[dict[str, str]]]] | None = None
    #: The state of its real-time subscriptions, when its platform pushes messages through some.
    subscription_health: Callable[[], Awaitable[Any]] | None = None


_PROFILES = AdapterPackage("app.channels.profiles", ChannelProfile)


def channel_profile(channel: str | None) -> ChannelProfile | None:
    """The profile of *channel*, ``None`` when it is no messaging channel (the web chat)."""
    return _PROFILES.get(channel)


def channel_profiles() -> dict[str, ChannelProfile]:
    """Every messaging channel's profile, in the order of :class:`ChannelType`."""
    return {channel.value: profile for channel in ChannelType if (profile := _PROFILES.get(channel.value)) is not None}
