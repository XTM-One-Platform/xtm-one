"""Text of a Teams message sent through Bot Framework.

It goes out as ``extendedmarkdown`` (headings, tables and code as written),
or in the default ``markdown`` mode when it holds what the extended one reads
differently. An image stays in the text only from a trusted media host, and
never when a card of its own shows it.
"""

from __future__ import annotations

import pytest

from app.channels.base import OutboundMessage, resolve_channel_images
from app.channels.teams import TeamsChannel
from app.services.teams_format import teams_bot_text_fields

GIF = "https://media2.giphy.com/media/abc/giphy-downsized.gif?cid=x&rid=y"
ELSEWHERE = "https://tracker.example/pixel.gif?q=secret"
TABLE = "| Name | State |\n|---|---|\n| api | up |"


def _channel() -> TeamsChannel:
    return TeamsChannel("https://smba.trafficmanager.net/emea", "19:x@thread.v2", "token")


def test_headings_tables_and_code_are_sent_as_written() -> None:
    fields = teams_bot_text_fields(f"## Status\n\n{TABLE}\n\n```sh\necho $A $B <x>\n```")

    assert fields["textFormat"] == "extendedmarkdown"
    assert "## Status" in fields["text"]
    assert TABLE in fields["text"]
    assert "echo $A $B <x>" in fields["text"]


@pytest.mark.parametrize(
    "body",
    [
        "## Cost\n\nFrom $5 to $10",
        "## Cost\n\n$$x$$",
        "## Note\n\nline<br>other",
        "## Note\n\nThe <p> wrapper",
        "## Note\n\n<!-- hidden -->",
    ],
)
def test_math_signs_and_html_keep_the_default_mode(body: str) -> None:
    fields = teams_bot_text_fields(body)

    assert fields["textFormat"] == "markdown"
    assert "## " not in fields["text"]


@pytest.mark.parametrize("body", ["It costs $5", "Run `echo $A $B`", "Is a < b > c?", "<https://example.com>"])
def test_what_cannot_be_math_or_html_is_sent_extended(body: str) -> None:
    assert teams_bot_text_fields(body)["textFormat"] == "extendedmarkdown"


@pytest.mark.parametrize(
    "image",
    [
        f"![pixel]({ELSEWHERE})",
        f'![pixel](<{ELSEWHERE}> "title")',
        f"``a ` b`` then ![pixel]({ELSEWHERE})",
        f"\\` ![pixel]({ELSEWHERE}) `",
    ],
)
def test_an_image_of_another_host_is_written_as_its_alt_text(image: str) -> None:
    text = teams_bot_text_fields(f"Here: {image}")["text"]

    assert "pixel" in text
    assert "tracker.example" not in text


@pytest.mark.parametrize(
    "body",
    [
        f"![pixel][ref]\n\n[ref]: {ELSEWHERE}",
        f"![a [nested] alt]({ELSEWHERE})",
        "![wiki](https://tracker.example/a_(b).gif)",
    ],
)
def test_other_image_syntaxes_become_links(body: str) -> None:
    assert "![" not in teams_bot_text_fields(body)["text"]


def test_a_trusted_image_stays_in_the_text_when_no_card_shows_it() -> None:
    assert f"![cat]({GIF})" in teams_bot_text_fields(f"![cat]({GIF})")["text"]


def test_a_reply_image_is_shown_once_by_its_card() -> None:
    text, images = resolve_channel_images(
        f"Here it is.\n\n![cat]({GIF})", "https://xtm.example", media_hosts={"giphy.com"}
    )
    message = OutboundMessage(
        text=text,
        channel_thread_id="t",
        channel_user_id="u",
        metadata={"embedded_images": [{"alt_text": i.alt_text, "public_url": i.public_url} for i in images]},
    )

    body, card = _channel()._build_activities(message)

    assert body["text"] == "Here it is."
    assert card["attachments"][0]["content"]["images"] == [{"url": GIF}]


def test_a_reply_that_is_only_an_image_sends_only_its_card() -> None:
    message = OutboundMessage(
        text=f"![cat]({GIF})",
        channel_thread_id="t",
        channel_user_id="u",
        metadata={"embedded_images": [{"alt_text": "cat", "public_url": GIF}]},
    )

    activities = _channel()._build_activities(message)

    assert len(activities) == 1
    assert activities[0]["attachments"][0]["contentType"] == "application/vnd.microsoft.card.hero"


def test_an_image_inside_a_sentence_leaves_its_alt_text() -> None:
    fields = teams_bot_text_fields(f"See ![cat]({GIF}) here", card_urls={GIF})

    assert fields["text"] == "See cat here"
