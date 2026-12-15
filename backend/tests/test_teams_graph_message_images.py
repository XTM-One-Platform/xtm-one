"""Images of a Teams message posted through Microsoft Graph.

The HTML body of a chatMessage shows no ``<img>``: an image on a trusted media
host goes into an Adaptive Card, any other one is written as its alt text and
its address is never forwarded. Covers the message tools' builder, the agent
account's reply and a bot's chat card.
"""

from __future__ import annotations

import json
from typing import Any

import pytest
from app.integrations.providers.microsoft._cards import (MAX_CARD_BYTES,
                                                         build_chat_message,
                                                         message_bytes)
from app.integrations.providers.microsoft._teams import _teams_card_lines
from app.integrations.providers.teams_bot import _card_must_stay_card
from app.services.agent_accounts.providers.microsoft_teams import \
    MicrosoftTeamsProvider

GIF = "https://media2.giphy.com/media/abc/giphy-downsized.gif?cid=x&rid=y"
ELSEWHERE = "https://tracker.example/pixel.gif?q=secret"


def _cards(payload: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        json.loads(item["content"])
        for item in payload.get("attachments") or []
        if item["contentType"] == "application/vnd.microsoft.card.adaptive"
    ]


@pytest.mark.parametrize(
    "message",
    [f"Well done!\n\n![Party]({GIF})", f'<p>Well done!</p><p><img src="{GIF.replace("&", "&amp;")}" alt="Party"></p>'],
    ids=["markdown", "html"],
)
def test_a_trusted_image_goes_into_a_card(message: str) -> None:
    payload, error = build_chat_message(message)

    assert error is None
    body = payload["body"]["content"]
    assert "Well done!" in body
    assert "<img" not in body and "giphy" not in body and "<p></p>" not in body
    assert f'<attachment id="{payload["attachments"][0]["id"]}"></attachment>' in body
    assert _cards(payload)[0]["body"] == [{"type": "Image", "url": GIF, "altText": "Party"}]


def test_any_other_image_is_its_alt_text_only() -> None:
    payload, error = build_chat_message(f"See ![the chart]({ELSEWHERE}) here")

    assert error is None
    assert "See the chart here" in payload["body"]["content"]
    assert "tracker.example" not in json.dumps(payload)
    assert "attachments" not in payload


def test_an_image_in_code_stays_code() -> None:
    payload, _ = build_chat_message(f"```\n![Party]({GIF})\n```")

    assert "![Party]" in payload["body"]["content"]
    assert "attachments" not in payload


def test_each_address_once_and_at_most_four() -> None:
    urls = [f"https://media.giphy.com/media/{n}.gif" for n in range(6)]
    payload, _ = build_chat_message("\n\n".join(f"![gif {n}]({url})" for n, url in enumerate([urls[0], *urls])))

    assert [element["url"] for element in _cards(payload)[0]["body"]] == urls[:4]
    assert "gif 5" in payload["body"]["content"] and "gif 6" in payload["body"]["content"]


def test_an_image_the_given_card_shows_is_not_repeated() -> None:
    card = {"type": "AdaptiveCard", "version": "1.4", "body": [{"type": "Image", "url": GIF}]}

    payload, error = build_chat_message(f"![Party]({GIF})", card=card)

    assert error is None
    assert _cards(payload) == [card]


def test_an_image_card_that_does_not_fit_leaves_the_alt_text() -> None:
    card = {"type": "AdaptiveCard", "version": "1.4", "body": [{"type": "TextBlock", "text": ""}]}
    base, _ = build_chat_message("Party", card=card)
    card["body"][0]["text"] = "x" * (MAX_CARD_BYTES - message_bytes(base) - 100)

    payload, error = build_chat_message(f"![Party]({GIF})", card=card)

    assert error is None
    assert _cards(payload) == [card]
    assert "Party" in payload["body"]["content"]


@pytest.mark.asyncio
async def test_an_agent_account_reply_carries_the_image_card() -> None:
    payload = await MicrosoftTeamsProvider()._reply_body(None, {}, f"Here\n\n![Party]({GIF})")  # type: ignore[arg-type]

    assert _cards(payload)[0]["body"][0]["url"] == GIF
    assert "Here" in payload["body"]["content"]


def test_an_image_card_reads_back_as_its_alt_text() -> None:
    lines: list[str] = []
    _teams_card_lines(_cards(build_chat_message(f"![Party]({GIF})")[0])[0], lines)

    assert lines == ["[image: Party]"]


def test_a_bot_chat_card_with_a_media_image_stays_a_card() -> None:
    def card(url: str) -> dict[str, Any]:
        return {"type": "AdaptiveCard", "body": [{"type": "Image", "url": url}]}

    assert _card_must_stay_card(card(GIF))
    assert not _card_must_stay_card(card(ELSEWHERE))
