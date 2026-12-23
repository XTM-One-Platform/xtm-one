"""The links and inline images of a long Outlook thread: nothing lost in silence, nothing repeated.

A reply in a long thread quotes the same signature with every message: its
links, each time under another Safe Links URL, filled the link list and pushed
a real link out with no notice, and its icons were listed one line per copy.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from urllib.parse import quote

import pytest

import app.integrations.providers.microsoft as ms
from app.integrations.providers.microsoft._body_links import MAX_BODY_LINKS, body_links, link_destination
from app.tools.base import CallableToolExecutor, ToolCall

MESSAGE_ID = "AAMkAGI2NGVhZTVlLTI1OGMtNDI4My1iZmVmLTI1ZmM5OWM5MTIwNgBGAAAAAADUuTJK1K9aTpCdqXop_4NaBwCd9nJ-tVys"
CONTRACT = "https://files.example.com/contract.pdf"
SIGNATURE = [f"https://signature.example.com/icon/{i}" for i in range(6)]


def _safe(url: str, seed: object) -> str:
    return (
        f"https://eur01.safelinks.protection.outlook.com/?url={quote(url, safe='')}"
        f"&amp;data=05%7C{seed}&amp;sdata=s{seed}%3D&amp;reserved=0"
    )


def _anchor(url: str) -> str:
    return f'<a href="{url}">x</a>'


def _thread() -> str:
    """Six signature links repeated in four quoted messages, then the one link that matters."""
    quoted = "".join(_anchor(_safe(url, f"{n}-{i}")) for n in range(4) for i, url in enumerate(SIGNATURE))
    return quoted + _anchor(CONTRACT)


def _image(attachment_id: str, name: str, size: int, **extra: Any) -> dict[str, Any]:
    return {"id": attachment_id, "name": name, "contentType": "image/png", "size": size, "isInline": True, **extra}


@pytest.fixture
def graph(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    state = SimpleNamespace(html="", attachments=[], listings=0)

    async def _fake(_client: Any, _method: str, url: str, *_args: Any, **_kwargs: Any) -> tuple[Any, None]:
        if url.endswith("/attachments"):
            state.listings += 1
            payload: dict[str, Any] = {"value": state.attachments}
        else:
            payload = {"id": MESSAGE_ID, "subject": "S", "hasAttachments": bool(state.attachments)}
            payload["body"] = {"content": state.html}
        return SimpleNamespace(status_code=200, json=lambda: payload), None

    monkeypatch.setattr(ms._common, "safe_request", _fake)
    return state


async def _call(name: str, **arguments: Any) -> str:
    executor = CallableToolExecutor()
    ms.build_tools(token="dummy", executor=executor)
    return (await executor.execute_tool(ToolCall(id="c1", name=name, arguments=arguments))).content


async def _read(**arguments: Any) -> str:
    return await _call("get_microsoft_email", message_id=MESSAGE_ID, **arguments)


async def test_each_destination_is_listed_once_and_the_real_link_is_kept(graph: SimpleNamespace) -> None:
    graph.html = _thread()
    answer = await _read()
    listed = "Links in the body:\n" + "".join(f"- {url}\n" for url in [*SIGNATURE, CONTRACT])
    assert listed in answer
    assert "safelinks" not in answer and "left out" not in answer


async def test_a_cut_list_says_how_many_links_it_leaves_out_and_full_lists_gives_them(graph: SimpleNamespace) -> None:
    urls = [f"https://example.com/{i}" for i in range(MAX_BODY_LINKS + 3)]
    graph.html = "".join(_anchor(url) for url in urls)
    answer = await _read()
    assert answer.count("- https://example.com/") == MAX_BODY_LINKS
    assert "[3 more links left out; call again with full_lists=true for all]" in answer

    full = await _read(full_lists=True)
    assert all(f"- {url}\n" in full for url in urls) and "left out" not in full


@pytest.mark.parametrize(
    "html",
    [
        "<blockquote>{old}</blockquote>{new}",
        "<blockquote><blockquote>{old}</blockquote>{old}</blockquote>{new}",
        '{new}<div id="x_divRplyFwdMsg">From: A</div>{old}',
    ],
)
def test_the_links_of_the_new_message_come_first(html: str) -> None:
    old, new = "https://example.com/old", "https://example.com/new"
    assert body_links(html.format(old=_anchor(old), new=_anchor(new))) == [new, old]


def test_only_a_safe_link_is_unwrapped() -> None:
    share = "https://contoso.sharepoint.com/:w:/s/sales/Shared%20Files?e=a+b&at=9"
    assert body_links(_anchor(_safe(share, 1))) == [share]
    assert body_links(_anchor(_safe(_safe(CONTRACT, 1).replace("&amp;", "&"), 2))) == [CONTRACT]
    for url in (
        f"https://tracker.example.com/?url={quote(CONTRACT, safe='')}",
        f"https://safelinks.protection.outlook.com.evil.example/?url={quote(CONTRACT, safe='')}",
        "https://eur01.safelinks.protection.outlook.com/?data=1",
        "https://eur01.safelinks.protection.outlook.com/?url=javascript%3Aalert(1)",
        "https://eur01.safelinks.protection.outlook.com/?url=https%3A%2F%2Fa.example%0A-%20https%3A%2F%2Fb.example",
        "https://[broken/?url=x",
    ):
        assert link_destination(url) == url


async def test_repeated_icons_share_one_line_and_files_and_screenshots_keep_theirs(graph: SimpleNamespace) -> None:
    icons = [_image(f"ICON-{n}-{i}", f"icon{i}.png", 1000 + i) for n in range(20) for i in range(3)]
    pdf = {"id": "PDF", "name": "offer.pdf", "contentType": "application/pdf", "size": 9000, "isInline": False}
    graph.attachments = [*icons[:30], pdf, _image("SHOT", "image001.png", 88_000), *icons[30:]]
    answer = await _read()

    assert "Attachments (62):" in answer
    assert "- offer.pdf (application/pdf, 8.8 KB) - attachment_id: PDF\n" in answer
    assert "- image001.png (image/png, 85.9 KB, inline) - attachment_id: SHOT\n" in answer
    (summary,) = [line for line in answer.splitlines() if "ICON-" in line]
    assert summary.startswith("- 60 repeated inline images, 3 distinct")
    for i in range(3):
        assert f"icon{i}.png (image/png, 1.0 KB) x20 - attachment_id: ICON-0-{i}" in summary

    full = await _read(full_lists=True)
    assert all(f"attachment_id: {icon['id']}\n" in full for icon in icons) and "repeated" not in full


async def test_different_images_under_one_name_are_both_listed(graph: SimpleNamespace) -> None:
    graph.attachments = [_image("A", "image001.png", 5000), _image("B", "image001.png", 90_000)]
    answer = await _read()
    assert "attachment_id: A\n" in answer and "attachment_id: B\n" in answer
    assert "repeated" not in answer


async def test_repeated_files_and_images_of_unknown_size_are_never_grouped(graph: SimpleNamespace) -> None:
    pdf = {"name": "offer.pdf", "contentType": "application/pdf", "size": 9000, "isInline": False}
    graph.attachments = [{**pdf, "id": "P1"}, {**pdf, "id": "P2"}, _image("Z1", "a.png", 0), _image("Z2", "a.png", 0)]
    answer = await _read()
    assert all(f"attachment_id: {i}\n" in answer for i in ("P1", "P2", "Z1", "Z2"))
    assert "Duplicate file attachments (same name and size): offer.pdf x2" in answer


async def test_a_later_window_neither_repeats_nor_requests_the_lists(graph: SimpleNamespace) -> None:
    graph.html = _thread() + "<p>" + "word " * 6000 + "</p>"
    graph.attachments = [_image("SHOT", "image001.png", 88_000)]
    assert "SHOT" in await _read()
    assert graph.listings == 1

    later = await _read(body_offset=20_000)
    assert "Attachments and links in the body: listed by the read without body_offset." in later
    assert "SHOT" not in later and CONTRACT not in later
    assert graph.listings == 1


async def test_an_event_read_uses_the_same_lists(graph: SimpleNamespace) -> None:
    graph.html = _thread()
    graph.attachments = [_image(f"ICON-{i}", "icon.png", 1000) for i in range(4)]
    answer = await _call("get_microsoft_calendar_event", event_id="EVENT")
    assert answer.count(f"- {CONTRACT}\n") == 1 and "Links in the description:\n" in answer
    assert "- 4 repeated inline images, 1 distinct" in answer

    full = await _call("get_microsoft_calendar_event", event_id="EVENT", full_lists=True)
    assert all(f"attachment_id: ICON-{i}\n" in full for i in range(4))


def test_both_readers_declare_full_lists_off_by_default() -> None:
    tools = {t.name: t for t in ms.build_tools(token="dummy", executor=CallableToolExecutor())}
    for name in ("get_microsoft_email", "get_microsoft_calendar_event"):
        prop = tools[name].input_schema["properties"]["full_lists"]
        assert prop["type"] == "boolean" and prop["default"] is False
        assert len(prop["description"]) <= 200
