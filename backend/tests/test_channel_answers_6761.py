# SPDX-License-Identifier: Apache-2.0

"""What each messaging channel answers, whoever declares it (#6761).

The generic layers read a channel's facts from its profile
(``app/channels/profiles``). These tests pin the answers themselves, on every
channel and on a channel nobody declares: moving a fact never changes one.
"""

from __future__ import annotations

import hashlib
import json
from types import SimpleNamespace

import pytest
from fastapi import FastAPI

from app.api.v1 import channel_bots, chat_continuation
from app.channels import router as channel_router
from app.services import channel_continuation, output_format
from app.services.mention_dispatch import MentionReply, MentionTarget, compose_channel_reply

CHANNELS = ("slack", "teams", "whatsapp", "telegram", "discord", "google_chat")


def _digest(value: object) -> str:
    return hashlib.sha256(json.dumps(value, ensure_ascii=False).encode()).hexdigest()


def test_the_bot_catalog_is_served_as_it_was_in_the_same_order() -> None:
    assert {provider: _digest(entry) for provider, entry in channel_bots.CHANNEL_BOT_CATALOG.items()} == CATALOG
    assert list(channel_bots.CHANNEL_BOT_CATALOG) == list(CATALOG)


@pytest.mark.parametrize("channel", CHANNELS)
def test_an_agent_is_told_the_markup_of_the_channel(channel: str) -> None:
    prompt = output_format.build_output_format_prompt("html", channel)
    assert _digest(prompt) == FORMATS[channel]


@pytest.mark.parametrize("channel", ["web", "web_embed", "email", None])
def test_a_channel_without_a_markup_of_its_own_keeps_the_agent_format(channel: str | None) -> None:
    assert output_format.build_output_format_prompt("html", channel) == output_format.build_output_format_prompt("html")


def test_only_a_slack_reply_is_stored_with_a_markup_of_its_own() -> None:
    answers = {channel: output_format.override_content_format(channel) for channel in (*CHANNELS, "web", None)}
    assert answers == dict.fromkeys((*CHANNELS, "web", None)) | {"slack": "slack_mrkdwn"}
    assert output_format.read_content_format({"content_format": "slack_mrkdwn"}) == "slack_mrkdwn"
    for unknown in ({"content_format": "markdown"}, {"content_format": None}, {}, None):
        assert output_format.read_content_format(unknown) is None


@pytest.mark.parametrize(
    ("channel", "marker"),
    [
        ("slack", "*"),
        ("teams", "**"),
        ("whatsapp", "*"),
        ("telegram", "*"),
        ("discord", "**"),
        ("google_chat", "*"),
        ("web", "**"),
        ("unknown", "**"),
    ],
)
def test_a_reply_names_its_agent_in_the_bold_of_the_channel(channel: str, marker: str) -> None:
    replies = [MentionReply(target=MentionTarget(agent_id="a", name="Triage"), text="Done")]
    assert compose_channel_reply(channel, replies) == f"{marker}Triage{marker}\nDone"


def test_a_channel_is_named_in_a_sentence() -> None:
    names = {channel: channel_continuation.channel_label(channel) for channel in (*CHANNELS, "web_embed", "other")}
    assert names == {
        "slack": "Slack",
        "teams": "Microsoft Teams",
        "whatsapp": "WhatsApp",
        "telegram": "Telegram",
        "discord": "Discord",
        "google_chat": "Google Chat",
        "web_embed": "the embedded chat",
        "other": "other",
    }


@pytest.mark.parametrize(
    ("channel", "thread", "private"),
    [
        ("slack", "D123:1.2", True),
        ("slack", "C123:1.2", False),
        ("slack", "a:1", False),
        ("teams", "a:1", True),
        ("teams", "19:x@thread.v2", False),
        ("teams", "D123:1.2", False),
        ("whatsapp", "D123", False),
        ("discord", "D123", False),
        ("slack", None, False),
        (None, "D123", False),
    ],
)
def test_only_a_direct_message_with_a_continuable_bot_is_private(
    channel: str | None, thread: str | None, private: bool
) -> None:
    assert channel_continuation.is_private_channel_thread(channel, thread) is private


def test_the_channels_a_conversation_continues_in_and_their_refusals() -> None:
    assert channel_continuation.CONTINUABLE_CHANNELS == ("slack", "teams")

    def refusal(channel: str, thread: str) -> str | None:
        return channel_continuation.not_continuable_detail(
            SimpleNamespace(channel=channel, channel_thread_id=thread, user_id="u")
        )

    assert refusal("slack", "D1:1") is None
    assert refusal("teams", "19:x") == (
        "This conversation is a Microsoft Teams thread shared with other people. Continue it in Microsoft Teams."
    )
    assert refusal("discord", "1") == "This conversation can only be continued in Discord."


async def test_the_platform_chat_names_the_channels_a_conversation_continues_in() -> None:
    class _Unbound:
        async def execute(self, _statement: object) -> SimpleNamespace:
            return SimpleNamespace(scalar_one_or_none=lambda: None)

    conv = SimpleNamespace(id="c", channel="slack", channel_thread_id="D1:1", user_id="u")
    assert await channel_continuation.platform_chat_refusal(_Unbound(), conv) == (  # type: ignore[arg-type]
        "This conversation is continued in Slack or Teams. Continue it there or in the web app."
    )


def test_the_api_offers_the_same_channels_to_continue_in() -> None:
    app = FastAPI()
    app.include_router(chat_continuation.router)
    schema = app.openapi()
    expected = {"type": "string", "enum": ["slack", "teams"], "title": "Channel"}
    assert schema["components"]["schemas"]["ChannelBindingCreate"]["properties"]["channel"] == expected
    delete = schema["paths"]["/conversations/{conversation_id}/channel-bindings/{channel}"]["delete"]
    assert [p["schema"] for p in delete["parameters"] if p["name"] == "channel"] == [expected]


def test_a_file_download_follows_a_redirect_from_two_vendor_endpoints_only() -> None:
    endpoints = channel_router._REDIRECTING_CONTENT_ENDPOINTS
    assert sorted(endpoints) == ["https://chat.googleapis.com/v1/media/", "https://graph.microsoft.com/"]
    for other in (
        "https://graph.microsoft.com.evil.example/",
        "https://chat.googleapis.com/v1/spaces/",
        "https://files.slack.com/files-pri/T1-F1/x.png",
        "https://api.telegram.org/file/bot1/x",
        "",
    ):
        assert not other.startswith(endpoints), other


@pytest.mark.parametrize("provider", ["whatsapp_bot", "telegram_bot", "googlechat_bot", "discord_bot", "unknown_bot"])
async def test_a_bot_whose_platform_lists_no_channel_answers_an_empty_list(provider: str) -> None:
    assert await channel_bots._list_platform_channels(SimpleNamespace(provider=provider)) == []  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "provider", ["slack_bot", "teams_bot", "whatsapp_bot", "telegram_bot", "googlechat_bot", "discord_bot"]
)
async def test_a_bot_lists_the_tools_its_catalog_entry_shows(provider: str, monkeypatch: pytest.MonkeyPatch) -> None:
    async def _bot(*_args: object, **_kwargs: object) -> SimpleNamespace:
        return SimpleNamespace(id="b", provider=provider)

    monkeypatch.setattr(channel_bots, "get_user_channel_bot", _bot)
    user = SimpleNamespace(id="u", is_admin=True)
    listed = await channel_bots.list_channel_bot_tools("b", user=user, db=None)  # type: ignore[arg-type]
    shown = channel_bots._build_catalog_tools().get(provider, [])
    assert [tool["name"] for tool in listed["tools"]] == [tool.name for tool in shown]
    assert shown


#: The digest of each entry, in the order an administrator is offered them.
CATALOG: dict[str, str] = {
    "slack_bot": "a883af38bca40b892fe059f3a105426ea66ffd658b1722c8dcebd768369d03f7",
    "teams_bot": "546a46de6cb693049207567ca85dd09a7e65b194f6ad60a80eed8f9c71de4094",
    "whatsapp_bot": "392239e58f8a7358649717d1dce341aaa70c989166d9b8458a5d72a35f6d0f6b",
    "telegram_bot": "b391d880d46a9607ed89130c1da04bca29a4cf95a747bb57c57e9bc6c6e7bb81",
    "googlechat_bot": "33bf749ad68e3b8b1dfa84bf03b9225ebccd7104e04550d3eb64d097d39a84d1",
    "discord_bot": "1b9b208236acb08f022b359325fa2287d7d6449016edc561da89763589e8f93d",
}
#: The digest of what an agent answering on the channel is told.
FORMATS: dict[str, str] = {
    "slack": "371a6accbd9dd9e327be70de1d16b142ece2da67136a5e8867c2e1d82c2bc11c",
    "teams": "734ba5cee16e9b48a75f8739062693b47b0ce9131052b6309c300445b1aa9ef3",
    "whatsapp": "b2c4ff0a79646e65ac09651bf285cab6a11ce5c710b03660c26b784710979a0a",
    "telegram": "6de3654d3dc66fda7cb39307c8ed58176ce3ab9a9e15fdf8a45e07c313da61a8",
    "discord": "dd2af2a15f65ed03b46d25799779573711a5c5069d73555505eebdfb0d710835",
    "google_chat": "530436e10f09cc146cb7854a8994ec954e8cf98e78c023011c9cf5b5b6724df3",
}
