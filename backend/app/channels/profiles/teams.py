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
    from app.models.channel_bot import ChannelBot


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


async def _list_channels(bot: ChannelBot) -> list[dict[str, str]]:
    from app.channels.teams import list_bot_channels

    return await list_bot_channels(bot)


async def _send_proactive(outbound: OutboundMessage) -> None:
    from app.channels.teams import send_proactive

    await send_proactive(outbound)


async def _upkeep() -> int:
    from app.channels.teams import renew_private_channel_subscriptions

    return await renew_private_channel_subscriptions()


#: What an administrator reads and fills in to connect the bot.
_BOT_FORM: dict[str, Any] = {
    "name": "Microsoft Teams",
    "fields": ["client_id", "client_secret"],
    "extra_fields": {"tenant_id": "Entra ID (Azure AD) Tenant ID"},
    "description": "Chat with agents inside Microsoft Teams.",
    "webhook_path": "/api/channels/teams/messages",
    "setup_guide": {
        "title": "Microsoft Teams Bot Setup",
        "url": "https://portal.azure.com/#view/Microsoft_AAD_RegisteredApps/ApplicationsListBlade",
        "steps": [
            "In the Azure portal, go to Entra ID > App registrations > New registration. Note the Application (client) ID and Directory (tenant) ID.",
            "Under Certificates & secrets, create a new Client secret and copy the value.",
            "Under API permissions, add the Microsoft Graph **application** permissions listed below. Then click 'Grant admin consent'.",
            "Create an Azure Bot resource from https://portal.azure.com/#view/HubsExtension/BrowseResource/resourceType/Microsoft.BotService%2FbotServices. Use 'Single Tenant' and 'Use existing app registration' with the Application ID from step 1.",
            "In the Azure Bot resource > Settings > Configuration, set the Messaging endpoint to: {base_url}/api/channels/teams/messages",
            "In the Azure Bot resource > Channels, add the Microsoft Teams channel.",
            "Create the Teams app package in the Teams Developer Portal: https://dev.teams.microsoft.com/apps. Start from the example app manifest below: replace `<YOUR_APP_ID>` with the Application ID from step 1, `your-domain.com` with your platform's domain and the `developer` block (`Your Company`, the `example.com` URLs) with your organization's name, website, privacy and terms pages, and keep the RSC permissions listed below (`ChannelMessage.Read.Group`, `ChatMessage.Read.Chat`, `ChannelMember.Read.Group`) under `authorization.permissions.resourceSpecific`.",
            "Package the manifest with two icons, `color.png` (192×192) and `outline.png` (32×32, a white outline on a transparent background), all three at the root of a .zip file (no folder inside it), and install the bot in your Teams tenant via the Teams admin center or by sideloading the app package.",
        ],
        "permissions": [
            {
                "scope": "Tenant ID",
                "description": "The Directory (tenant) ID from Entra ID > App registrations > Overview",
            },
            {
                "scope": "Client ID",
                "description": "The Application (client) ID from Entra ID > App registrations > Overview",
            },
            {
                "scope": "Client Secret",
                "description": "The secret value from Entra ID > App registrations > Certificates & secrets",
            },
            {
                "scope": "Channel.ReadBasic.All",
                "description": "Read the names and descriptions of all channels (application permission, requires admin consent)",
            },
            {
                "scope": "Chat.Create",
                "description": "Create chats (application permission, requires admin consent)",
            },
            {
                "scope": "Chat.Read.WhereInstalled",
                "description": "Read all chat messages for chats where the Teams app is installed (application permission, requires admin consent)",
            },
            {
                "scope": "Chat.ReadWrite.WhereInstalled",
                "description": "Read and write all chat messages for chats where the Teams app is installed (application permission, requires admin consent)",
            },
            {
                "scope": "ChatMember.Read.WhereInstalled",
                "description": "Read the members of all chats where the Teams app is installed (application permission, requires admin consent)",
            },
            {
                "scope": "Team.ReadBasic.All",
                "description": "Get a list of all teams (application permission, requires admin consent)",
            },
            {
                "scope": "ChannelMessage.Read.Group (RSC)",
                "description": "Read channel messages in teams where the app is installed (resource-specific consent, declared in Teams app manifest)",
            },
            {
                "scope": "ChatMessage.Read.Chat (RSC)",
                "description": "Read chat messages in chats where the app is installed (resource-specific consent, declared in Teams app manifest)",
            },
            {
                "scope": "ChannelMember.Read.Group (RSC)",
                "description": "Receive membership events of shared and private channels the app is added to (resource-specific consent, declared in Teams app manifest)",
            },
        ],
        # ``{APP_NAME}`` placeholders are substituted in
        # ``list_channel_bot_catalog`` against the active
        # ``PlatformSettings.platform_name``, so the rendered manifest
        # example matches the current deployment branding (e.g.
        # "XTM One", "Filigran XTM One", or an admin-customised name)
        # instead of permanently advertising a single product.
        "manifest_example": '{\n  "$schema": "https://developer.microsoft.com/json-schemas/teams/v1.29/MicrosoftTeams.schema.json",\n  "manifestVersion": "1.29",\n  "version": "1.0.0",\n  "id": "<YOUR_APP_ID>",\n  "developer": {\n    "name": "Your Company",\n    "websiteUrl": "https://example.com",\n    "privacyUrl": "https://example.com/privacy",\n    "termsOfUseUrl": "https://example.com/terms"\n  },\n  "name": {\n    "short": "My {APP_NAME} Bot",\n    "full": "My {APP_NAME} Bot for Teams"\n  },\n  "description": {\n    "short": "AI assistant bot",\n    "full": "AI assistant bot powered by {APP_NAME}"\n  },\n  "icons": {\n    "outline": "outline.png",\n    "color": "color.png"\n  },\n  "accentColor": "#FFFFFF",\n  "supportsChannelFeatures": "tier1",\n  "bots": [\n    {\n      "botId": "<YOUR_APP_ID>",\n      "scopes": ["personal", "team", "groupChat"],\n      "supportsFiles": true,\n      "isNotificationOnly": false\n    }\n  ],\n  "composeExtensions": [\n    {\n      "botId": "<YOUR_APP_ID>",\n      "messageHandlers": [\n        {\n          "type": "link",\n          "value": {\n            "domains": ["your-domain.com"]\n          }\n        }\n      ]\n    }\n  ],\n  "permissions": ["identity", "messageTeamMembers"],\n  "validDomains": ["your-domain.com"],\n  "webApplicationInfo": {\n    "id": "<YOUR_APP_ID>",\n    "resource": "api://botid-<YOUR_APP_ID>"\n  },\n  "authorization": {\n    "permissions": {\n      "resourceSpecific": [\n        {\n          "name": "ChannelMessage.Read.Group",\n          "type": "Application"\n        },\n        {\n          "name": "ChatMessage.Read.Chat",\n          "type": "Application"\n        },\n        {\n          "name": "ChannelMember.Read.Group",\n          "type": "Application"\n        }\n      ]\n    }\n  }\n}',
    },
}


async def _notify_run(*args: Any) -> None:
    from app.channels.teams_run_notice import notify_run

    await notify_run(*args)


async def _subscription_health() -> Any:
    from app.channels.teams import graph_notification_health

    return await graph_notification_health()


ADAPTER = ChannelProfile(
    label="Microsoft Teams",
    hears_shared_channels=True,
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
    bot_form=_BOT_FORM,
    bot_form_rank=2,
    webhook_check_field="client_id",
    list_channels=_list_channels,
    subscription_health=_subscription_health,
)
