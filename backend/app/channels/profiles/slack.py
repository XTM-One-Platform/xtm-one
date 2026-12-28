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

"""The profile of the Slack channel."""

from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from app.channels.profile import ChannelProfile, DirectContinuation

if TYPE_CHECKING:
    from app.channels.base import InboundMessage, OutboundMessage
    from app.models.channel_bot import ChannelBot


async def _open_thread(email: str, text: str) -> str:
    from app.channels.slack import open_slack_dm_thread

    return await open_slack_dm_thread(email, text)


async def _post_queued_notice(inbound: InboundMessage, text: str) -> object:
    from app.channels.slack import post_queued_notice

    return await post_queued_notice(inbound, text)


async def _run_queued_message(inbound: InboundMessage) -> None:
    from app.channels.slack import run_queued_message

    await run_queued_message(inbound)


def _in_channel_thread(metadata: Mapping[str, Any]) -> bool:
    return metadata.get("channel_type", "") in ("channel", "group") or bool(metadata.get("is_threaded_reply"))


async def _prior_context(inbound: InboundMessage) -> str | None:
    from app.channels.slack import load_prior_context

    return await load_prior_context(inbound)


async def _list_channels(bot: ChannelBot) -> list[dict[str, str]]:
    from app.channels.slack import list_bot_channels

    return await list_bot_channels(bot)


async def _send_proactive(outbound: OutboundMessage) -> None:
    from app.channels.slack import send_proactive

    await send_proactive(outbound)


#: What an administrator reads and fills in to connect the bot.
_BOT_FORM: dict[str, Any] = {
    "name": "Slack",
    "fields": ["api_key"],
    "extra_fields": {"signing_secret": "Slack signing secret for request verification"},
    "description": "Receive and reply to messages in Slack channels and DMs.",
    "webhook_path": "/api/channels/slack/events",
    "setup_guide": {
        "title": "Slack Bot Setup",
        "url": "https://api.slack.com/apps",
        "steps": [
            "Go to api.slack.com/apps > Create New App > From scratch.",
            "Go to 'OAuth & Permissions' and add all Bot Token Scopes listed below.",
            "Go to 'Agents & Assistants' and turn on the 'App Agent' toggle to allow the bot to act as an assistant (enables typing indicators).",
            "Install the app to your workspace. Copy the 'Bot User OAuth Token' (xoxb-...).",
            "Go to 'Basic Information' and copy the 'Signing Secret'.",
            "Go to 'Event Subscriptions', enable events, and set the Request URL to: {base_url}/api/channels/slack/events",
            "Subscribe to bot events: message.im and app_mention. Optionally add message.channels if the bot should respond to ALL messages in channels (not just @mentions) — but do NOT subscribe to both message.channels and app_mention together, as @mentions would trigger duplicate responses.",
            "Invite the bot to the Slack channels where it should respond (type /invite @YourBotName).",
            "Go to 'Interactivity & Shortcuts', turn Interactivity on and set the Request URL to: {base_url}/api/channels/slack/interactions (decision cards are answered from their buttons).",
        ],
        "permissions": [
            {
                "scope": "app_mentions:read",
                "description": "View messages that directly mention the bot in conversations it is in",
            },
            {
                "scope": "assistant:write",
                "description": "Show typing/thinking indicators in conversations (requires App Agent enabled)",
            },
            {
                "scope": "channels:history",
                "description": "View messages and other content in public channels the bot has been added to",
            },
            {
                "scope": "channels:join",
                "description": "Join public channels in a workspace",
            },
            {
                "scope": "channels:read",
                "description": "View basic information about public channels in a workspace",
            },
            {"scope": "chat:write", "description": "Send messages as the bot"},
            {
                "scope": "groups:history",
                "description": "View messages and other content in private channels the bot has been added to",
            },
            {
                "scope": "groups:read",
                "description": "View basic information about private channels the bot has been added to",
            },
            {
                "scope": "im:history",
                "description": "View messages and other content in direct messages the bot has been added to",
            },
            {
                "scope": "im:read",
                "description": "View basic information about direct messages the bot has been added to",
            },
            {
                "scope": "im:write",
                "description": "Start direct messages with people",
            },
            {"scope": "users:read", "description": "View people in a workspace"},
            {
                "scope": "users:read.email",
                "description": "View email addresses of people in a workspace",
            },
        ],
    },
}


async def _notify_run(*args: Any) -> None:
    from app.channels.slack_run_notice import notify_run

    await notify_run(*args)


ADAPTER = ChannelProfile(
    label="Slack",
    hears_shared_channels=True,
    bot_provider="slack_bot",
    decision_card_surface="slack_card",
    flow_position=1,
    flow_delivery=True,
    notify_run=_notify_run,
    max_chars=39000,
    reply_rules="You are responding in Slack. Use Slack mrkdwn formatting:\n"
    "- Bold: *bold* (NOT **bold**)\n"
    "- Italic: _italic_ (NOT *italic*)\n"
    "- Strikethrough: ~text~\n"
    "- Code: `code` for inline, ```code``` for blocks\n"
    "- Links: <url|display text>\n"
    "- Lists: use simple bullet points with • or -\n"
    "- Blockquotes: > text\n"
    "- No headings (# is not supported in Slack)",
    reply_markup="slack_mrkdwn",
    bold="*",
    notices={
        "continuation_where_slack": {
            "en": "Reply in this thread to continue it here.",
            "es": "Responda en este hilo para continuarla aquí.",
            "fr": "Répondez dans ce fil pour la poursuivre ici.",
            "ja": "このスレッドで返信すると、ここで会話を続けられます。",
        },
    },
    continuation=DirectContinuation(
        short_label="Slack",
        # A DM channel id starts with ``D`` (``D...:<ts>``), a group one with ``C`` or ``G``.
        thread_prefix="D",
        where_notice="continuation_where_slack",
        open_thread=_open_thread,
        post_queued_notice=_post_queued_notice,
        run_queued_message=_run_queued_message,
    ),
    in_channel_thread=_in_channel_thread,
    # ``<channel id>:<thread ts>``.
    thread_id_marker=":",
    prior_context=_prior_context,
    send_proactive=_send_proactive,
    bot_form=_BOT_FORM,
    bot_form_rank=1,
    list_channels=_list_channels,
)
