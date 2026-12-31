"""Platform images inside the Teams messages the integration tools send and edit.

A Markdown image naming a platform file is posted through ``hostedContents`` at
the place the text gives it; one that cannot be embedded refuses the message
and is named. An edit that embeds no image keeps the ones the message shows,
and what Teams kept is read back, since Graph answers an edit with no message.
"""

from __future__ import annotations

import base64
import re
from typing import Any, cast

import pytest

from app.integrations.providers import microsoft as ms
from app.integrations.providers.microsoft import _message_images, build_tools
from app.tools.base import CallableToolExecutor, FileContext, ToolCall, ToolResult

GRAPH = "https://graph.microsoft.com/v1.0"
TEAM = "6c4d3b2a-1f0e-4d9c-8b7a-6f5e4d3c2b1a"
CHANNEL = "19:1b2c3d4e5f60718293a4b5c6d7e8f9a0@thread.tacv2"
CHAT = "48:notes"
MESSAGE_ID = "1789541727000"
FIRST = "aaaaaaaa-0000-4000-8000-000000000001"
SECOND = "bbbbbbbb-0000-4000-8000-000000000002"
OTHER = "cccccccc-0000-4000-8000-000000000003"
PNG = b"\x89PNG\r\n\x1a\n" + b"p" * 24
GIF = b"GIF89a" + b"g" * 24
WEBP = b"RIFF\x24\x00\x00\x00WEBPVP8 " + b"w" * 24

TWO_IMAGES = (
    f"First step\n\n![The sign-in page](file:{FIRST})\n\nSecond step\n\n"
    f"![The result](/api/v1/chat/files/{SECOND}/download)"
)
HOSTED_SRC = f"{GRAPH}/chats/{CHAT}/messages/{MESSAGE_ID}/hostedContents/aWQ9/$value"
SHOWN = f'<p>Old</p><p><img src="{HOSTED_SRC}" width="640" height="360" alt="Before &amp; after" itemid="x"></p>'
KEPT = f'<p><img src="{HOSTED_SRC}" alt="Before &amp; after" width="640" height="360"></p>'

_POSTS = [
    ("send_microsoft_chat_message", {"chat_id": CHAT}),
    ("send_microsoft_channel_message", {"team_id": TEAM, "channel_id": CHANNEL}),
    ("reply_microsoft_channel_message", {"team_id": TEAM, "channel_id": CHANNEL, "message_id": "1789541726000"}),
]
_EDITS = [
    ("update_microsoft_chat_message", {"chat_id": CHAT, "message_id": MESSAGE_ID}),
    ("update_microsoft_channel_message", {"team_id": TEAM, "channel_id": CHANNEL, "message_id": MESSAGE_ID}),
    (
        "update_microsoft_channel_message",
        {
            "team_id": TEAM,
            "channel_id": CHANNEL,
            "message_id": MESSAGE_ID,
            "parent_message_id": "1789541726000",
        },
    ),
]


class _Files:
    """The files of the conversation: id to bytes, name and declared type."""

    def __init__(self, **files: tuple[bytes, str, str]) -> None:
        self.files = {key.replace("_", "-"): value for key, value in files.items()}

    async def resolve_upload(self, file_id: str) -> tuple[bytes, str, str] | None:
        if file_id == OTHER:
            raise RuntimeError("storage is down")
        return {
            FIRST: (PNG, "sign-in.png", "image/png"),
            SECOND: (GIF, "result.png", "image/png"),
            **self.files,
        }.get(file_id)


class _Resp:
    def __init__(self, payload: Any, status_code: int = 200) -> None:
        self._payload = payload
        self.status_code = status_code

    def json(self) -> Any:
        return self._payload


class _Graph:
    """Graph as the message tools use it: it keeps the images of a write, unless told not to."""

    def __init__(self, shown: str = "<p>Old</p>", *, keeps: bool = True, refuses: bool = False) -> None:
        self.shown = shown
        self.keeps = keeps
        self.refuses = refuses
        self.writes: list[dict[str, Any]] = []

    async def __call__(
        self, _client: Any, method: str, _url: str, _provider: str, _action: str, **kwargs: Any
    ) -> tuple[_Resp | None, str | None]:
        if method == "get":
            return _Resp({"id": MESSAGE_ID, "body": {"contentType": "html", "content": self.shown}}), None
        payload = kwargs["json"]
        self.writes.append(payload)
        if self.refuses:
            return None, "Error: Microsoft Graph returned 400 (Bad Request)."
        content = payload["body"]["content"]
        hosted = re.sub(r"\.\./hostedContents/(\d+)/", f"{GRAPH}/chats/{CHAT}/messages/1/hostedContents/\\1/", content)
        self.shown = hosted if self.keeps else re.sub(r"<img[^>]*>", "", content)
        if method == "patch":
            return _Resp(None, 204), None
        return _Resp({"id": MESSAGE_ID, "body": {"contentType": "html", "content": self.shown}}), None


async def _call(
    monkeypatch: pytest.MonkeyPatch, graph: _Graph, tool: str, files: _Files | None = None, **arguments: Any
) -> ToolResult:
    monkeypatch.setattr(ms._common, "safe_request", graph)
    executor = CallableToolExecutor()
    executor.file_context = cast(FileContext, files or _Files())
    build_tools(token="dummy", executor=executor)
    return await executor.execute_tool(ToolCall(id="c1", name=tool, arguments=arguments))


def _assert_two_images(payload: dict[str, Any]) -> None:
    content = payload["body"]["content"]
    places = [
        content.index(part)
        for part in (
            "First step",
            '<img src="../hostedContents/1/$value" alt="The sign-in page">',
            "Second step",
            '<img src="../hostedContents/2/$value" alt="The result">',
        )
    ]
    assert places == sorted(places)
    assert "xtmimage" not in content and "/api/v1/" not in content
    # The bytes go as stored, typed by what they are and not by the declared name.
    assert payload["hostedContents"] == [
        {
            "@microsoft.graph.temporaryId": str(index),
            "contentBytes": base64.b64encode(data).decode(),
            "contentType": media_type,
        }
        for index, data, media_type in ((1, PNG, "image/png"), (2, GIF, "image/gif"))
    ]


@pytest.mark.parametrize(("tool", "where"), _POSTS)
async def test_a_post_shows_each_image_where_the_text_places_it(
    monkeypatch: pytest.MonkeyPatch, tool: str, where: dict[str, Any]
) -> None:
    graph = _Graph()

    result = await _call(monkeypatch, graph, tool, message=TWO_IMAGES, **where)

    assert not result.is_error, result.content
    _assert_two_images(graph.writes[0])
    assert "attachments" not in graph.writes[0]
    assert "Images embedded: 2." in result.content


@pytest.mark.parametrize(("tool", "where"), _POSTS)
async def test_a_post_whose_images_teams_dropped_says_so(
    monkeypatch: pytest.MonkeyPatch, tool: str, where: dict[str, Any]
) -> None:
    result = await _call(monkeypatch, _Graph(keeps=False), tool, message=TWO_IMAGES, **where)

    assert "Warning: Teams kept 0 of the 2 image(s)" in result.content


@pytest.mark.parametrize(("tool", "where"), [*_POSTS, *_EDITS])
@pytest.mark.parametrize(
    ("image", "reason"),
    [
        ("dddddddd-0000-4000-8000-000000000004", "was not found in this conversation"),
        (OTHER, "it could not be read (storage is down)"),
        ("eeeeeeee-0000-4000-8000-000000000005", "it is image/webp, and Teams shows PNG, JPEG and GIF"),
        ("ffffffff-0000-4000-8000-000000000006", "it is application/pdf, and Teams shows PNG, JPEG and GIF"),
    ],
    ids=["unknown", "unreadable", "webp", "pdf"],
)
async def test_an_image_that_cannot_be_embedded_refuses_the_message(
    monkeypatch: pytest.MonkeyPatch, tool: str, where: dict[str, Any], image: str, reason: str
) -> None:
    graph = _Graph()
    files = _Files(
        **{
            "eeeeeeee-0000-4000-8000-000000000005": (WEBP, "shot.webp", "image/webp"),
            "ffffffff-0000-4000-8000-000000000006": (b"%PDF-1.7", "report.pdf", "application/pdf"),
        }
    )

    result = await _call(monkeypatch, graph, tool, files, message=f"See\n\n![The chart](file:{image})", **where)

    assert result.is_error
    assert f"image 'The chart' (file {image}) cannot be embedded" in result.content
    assert reason in result.content and "Nothing was posted" in result.content
    assert graph.writes == []


async def test_images_over_the_size_of_a_message_refuse_it(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_message_images, "MAX_INLINE_IMAGE_BYTES", len(PNG) + 1)
    graph = _Graph()

    result = await _call(monkeypatch, graph, "send_microsoft_chat_message", chat_id=CHAT, message=TWO_IMAGES)

    assert result.is_error and graph.writes == []
    assert f"image 'The result' (file {SECOND}) cannot be embedded" in result.content
    assert "send it as a file instead" in result.content


@pytest.mark.parametrize(
    "message",
    [
        f"See ![shot](<file:{FIRST}>) here",
        f'See ![shot](file:{FIRST} "A title") here',
        f'<p>See <img src="file:{FIRST}" alt="shot"> here</p>',
    ],
    ids=["angle-brackets", "title", "html"],
)
async def test_every_way_to_write_the_image_is_embedded(monkeypatch: pytest.MonkeyPatch, message: str) -> None:
    graph = _Graph()

    result = await _call(monkeypatch, graph, "send_microsoft_chat_message", chat_id=CHAT, message=message)

    assert not result.is_error, result.content
    assert 'See <img src="../hostedContents/1/$value" alt="shot"> here' in graph.writes[0]["body"]["content"]


async def test_an_image_next_to_a_mention_and_a_card(monkeypatch: pytest.MonkeyPatch) -> None:
    graph = _Graph()

    result = await _call(
        monkeypatch,
        graph,
        "send_microsoft_channel_message",
        team_id=TEAM,
        channel_id=CHANNEL,
        message=f'<at id="0"></at> look:\n\n![shot](file:{FIRST})',
        mentions=[{"type": "tag", "id": "t1", "display_name": "Ops"}],
        card={"type": "AdaptiveCard", "version": "1.4", "body": []},
    )

    assert not result.is_error, result.content
    payload = graph.writes[0]
    assert '<at id="0">Ops</at> look:' in payload["body"]["content"]
    assert '<img src="../hostedContents/1/$value" alt="shot">' in payload["body"]["content"]
    assert len(payload["attachments"]) == 1 and len(payload["mentions"]) == 1


async def test_alt_text_is_escaped(monkeypatch: pytest.MonkeyPatch) -> None:
    graph = _Graph()

    await _call(
        monkeypatch,
        graph,
        "send_microsoft_chat_message",
        chat_id=CHAT,
        message=f'<p><img src="file:{FIRST}" alt="a &quot;b&quot; &lt;i&gt;"></p>',
    )

    assert 'alt="a &quot;b&quot; &lt;i&gt;"' in graph.writes[0]["body"]["content"]


async def test_an_external_image_and_an_image_in_code_are_sent_as_before(monkeypatch: pytest.MonkeyPatch) -> None:
    graph = _Graph()

    result = await _call(
        monkeypatch,
        graph,
        "send_microsoft_chat_message",
        chat_id=CHAT,
        message=f"See ![the chart](https://tracker.example/p.gif) and `![x](file:{FIRST})`",
    )

    assert not result.is_error, result.content
    assert "hostedContents" not in graph.writes[0]
    assert "See the chart and" in graph.writes[0]["body"]["content"]
    assert f"![x](file:{FIRST})" in graph.writes[0]["body"]["content"]
    assert "mages" not in result.content


@pytest.mark.parametrize(("tool", "where"), _EDITS)
async def test_an_edit_embeds_images_and_reads_them_back(
    monkeypatch: pytest.MonkeyPatch, tool: str, where: dict[str, Any]
) -> None:
    graph = _Graph()

    result = await _call(monkeypatch, graph, tool, message=TWO_IMAGES, **where)

    assert not result.is_error, result.content
    _assert_two_images(graph.writes[0])
    assert "Images embedded: 2." in result.content


@pytest.mark.parametrize(("tool", "where"), _EDITS)
async def test_an_edit_of_the_text_keeps_the_images(
    monkeypatch: pytest.MonkeyPatch, tool: str, where: dict[str, Any]
) -> None:
    graph = _Graph(SHOWN)

    result = await _call(monkeypatch, graph, tool, message="New", **where)

    assert not result.is_error, result.content
    assert graph.writes == [{"body": {"contentType": "html", "content": f"<p>New</p>{KEPT}"}}]
    assert "Images kept: 1." in result.content


async def test_an_edit_that_embeds_images_replaces_the_ones_shown(monkeypatch: pytest.MonkeyPatch) -> None:
    graph = _Graph(SHOWN)

    result = await _call(
        monkeypatch, graph, "update_microsoft_chat_message", chat_id=CHAT, message_id=MESSAGE_ID, message=TWO_IMAGES
    )

    _assert_two_images(graph.writes[0])
    assert HOSTED_SRC not in graph.writes[0]["body"]["content"]
    assert "Images embedded: 2. They replace the 1 image(s) it showed." in result.content


@pytest.mark.parametrize(("tool", "where"), _EDITS)
@pytest.mark.parametrize(("shown", "message", "count"), [("<p>Old</p>", TWO_IMAGES, 2), (SHOWN, "New", 1)])
async def test_an_edit_teams_accepts_without_its_images_says_so(
    monkeypatch: pytest.MonkeyPatch, tool: str, where: dict[str, Any], shown: str, message: str, count: int
) -> None:
    result = await _call(monkeypatch, _Graph(shown, keeps=False), tool, message=message, **where)

    assert f"Warning: read back after the edit, the message shows 0 of the {count} image(s) sent" in result.content


@pytest.mark.parametrize(("tool", "where"), _EDITS)
async def test_an_edit_microsoft_refuses_says_it_carried_images(
    monkeypatch: pytest.MonkeyPatch, tool: str, where: dict[str, Any]
) -> None:
    result = await _call(monkeypatch, _Graph(refuses=True), tool, message=TWO_IMAGES, **where)

    assert result.is_error
    assert "400 (Bad Request)" in result.content
    assert "The edit carried 2 image(s) and was not accepted." in result.content


def test_the_tools_say_how_to_embed_an_image() -> None:
    tools = {tool.name: tool.description for tool in build_tools(token="dummy", executor=CallableToolExecutor())}

    for name, _where in [*_POSTS, *_EDITS]:
        assert "![description](file:FILE_ID)" in tools[name]
    for name, _where in _EDITS:
        assert "keeps the images already shown" in tools[name]
