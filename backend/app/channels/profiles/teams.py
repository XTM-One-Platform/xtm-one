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

from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from app.channels.profile import ChannelProfile, DirectContinuation

if TYPE_CHECKING:
    from app.channels.base import InboundMessage, OutboundMessage


#: The bot cannot write to a person who never wrote to it.
CHAT_UNKNOWN_REASON = "teams_chat_unknown"


async def _open_thread(email: str, text: str) -> str:
    from app.channels.teams import post_to_teams_personal_chat

    return await post_to_teams_personal_chat(email, text)


async def _post_queued_notice(inbound: InboundMessage, text: str) -> object:
    from app.channels.teams import post_queued_notice

    return await post_queued_notice(inbound, text)


async def _run_queued_message(inbound: InboundMessage) -> None:
    from app.channels.teams import run_queued_message

    await run_queued_message(inbound)


async def _personal_chat(email: str) -> dict[str, Any] | None:
    from app.channels.teams import get_personal_conversation_reference

    return await get_personal_conversation_reference(email)


def _in_channel_thread(metadata: Mapping[str, Any]) -> bool:
    return bool(metadata.get("conversation_type", "") == "channel")


async def _prior_context(inbound: InboundMessage) -> str | None:
    from app.channels.teams import load_prior_context

    return await load_prior_context(inbound)


async def _send_proactive(outbound: OutboundMessage) -> None:
    from app.channels.teams import send_proactive

    await send_proactive(outbound)


async def _upkeep() -> int:
    from app.channels.teams import renew_private_channel_subscriptions

    return await renew_private_channel_subscriptions()


async def _notify_run(*args: Any) -> None:
    from app.channels.teams_run_notice import notify_run

    await notify_run(*args)


ADAPTER = ChannelProfile(
    label="Microsoft Teams",
    bot_provider="teams_bot",
    decision_card_surface="teams_card",
    decision_link_surfaces=("teams_chat", "teams_channel"),
    flow_position=2,
    flow_delivery=True,
    notify_run=_notify_run,
    # The Bot Framework cap is ~28 KB of serialized payload BYTES, not
    # characters: non-ASCII text (accents, emoji, CJK) encodes to multiple
    # bytes each, so the character budget stays well below 28 000 to leave
    # headroom for the JSON envelope and multi-byte characters.
    max_chars=20000,
    reply_rules="You are responding in Microsoft Teams. Use standard Markdown:\n"
    "- Bold: **bold**, Italic: *italic*\n"
    "- Headings: # ## ###\n"
    "- Code: `code` for inline, ```code``` for blocks\n"
    "- Lists: numbered (1. 2. 3.) and bullet (- or *)\n"
    "- Section labels are bold lines on their own, never list items. "
    "No nested lists: Teams flattens them.\n"
    "- Links: [text](url)\n"
    "- Tables are supported with | pipes",
    notices={
        "continuation_where_teams": {
            "en": "Every message you send in this chat continues it, until you send /new.",
            "es": "Cada mensaje que envíe en este chat la continúa, hasta que envíe /new.",
            "fr": "Chaque message que vous envoyez dans ce chat la poursuit, jusqu'à ce que vous envoyiez /new.",
            "ja": "/new を送信するまで、このチャットで送信するすべてのメッセージで会話が続きます。",
        },
        "teams_monitoring_stopped": {
            "en": "I've stopped monitoring this thread due to inactivity. Mention me again if you need my help!",
            "es": "He dejado de seguir este hilo por inactividad. Vuelva a mencionarme si necesita mi ayuda.",
            "fr": "J'ai cessé de suivre ce fil faute d'activité. Mentionnez-moi à nouveau si vous avez besoin de mon aide !",
            "ja": "操作がないため、このスレッドの監視を停止しました。サポートが必要なときは、もう一度メンションしてください。",
        },
    },
    continuation=DirectContinuation(
        short_label="Teams",
        # A personal chat id starts with ``a:``, a group one with ``19:``.
        thread_prefix="a:",
        where_notice="continuation_where_teams",
        open_thread=_open_thread,
        post_queued_notice=_post_queued_notice,
        run_queued_message=_run_queued_message,
        personal_chat=_personal_chat,
        chat_unknown_reason=CHAT_UNKNOWN_REASON,
    ),
    in_channel_thread=_in_channel_thread,
    # A reply carries its thread root (``...;messageid=<root>``).
    thread_id_marker=";messageid=",
    prior_context=_prior_context,
    send_proactive=_send_proactive,
    # ``/shares/{token}/driveItem/content`` answers 302 to a pre-authenticated location.
    redirecting_endpoints=("https://graph.microsoft.com/",),
    upkeep=_upkeep,
)
