"""Channel history paging, date window and keyword filter (xtm-one #3615).

``read_teams_bot_channel_messages`` used to read one Graph page and ignore
``@odata.nextLink``, so a busy channel showed only its last 50 top-level
messages.  These tests pin the paging, the cursor that resumes a read, the
validation of that cursor (it is tool input followed with the app token),
the ``since`` / ``until`` window, the keyword filter and the footer.
"""

from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from app.integrations.providers import teams_bot
from app.integrations.providers.microsoft import GRAPH_API
from app.tools.base import CallableToolExecutor

_TEAM = "team-1"
_CHANNEL = "19:chan@thread.tacv2"
_BASE = f"{GRAPH_API}/teams/{_TEAM}/channels/{_CHANNEL}/messages"


def _msg(index: int, day: int, text: str = "") -> dict[str, Any]:
    return {
        "id": f"m{index}",
        "messageType": "message",
        "from": {"user": {"displayName": f"User {index}"}},
        "createdDateTime": f"2026-11-{day:02d}T10:00:00.123Z",
        "body": {"contentType": "html", "content": f"<p>{text or f'note {index}'}</p>"},
    }


def _page(messages: list[dict[str, Any]], next_link: str | None) -> dict[str, Any]:
    page: dict[str, Any] = {"value": messages}
    if next_link:
        page["@odata.nextLink"] = next_link
    return page


class _Graph:
    """Fake ``safe_request`` serving pages by URL and recording each call."""

    def __init__(self, pages: dict[str, dict[str, Any]]) -> None:
        self.pages = pages
        self.urls: list[str] = []

    async def __call__(
        self, client: Any, method: str, url: str, provider: str, action: str, **kwargs: Any
    ) -> tuple[Any, None]:
        self.urls.append(url)
        resp = AsyncMock()
        payload = self.pages.get(url, {"value": []})
        resp.json = lambda p=payload: p
        return resp, None


def _executor(**kwargs: Any) -> CallableToolExecutor:
    executor = CallableToolExecutor()
    teams_bot.build_tools("tenant-1||client-1||secret-1", executor, **kwargs)
    return executor


async def _read(graph: _Graph, executor: CallableToolExecutor | None = None, **kwargs: Any) -> str:
    executor = executor or _executor()
    with (
        patch.object(teams_bot, "_acquire_token", new=AsyncMock(return_value="tok")),
        patch.object(teams_bot, "safe_request", new=graph),
    ):
        result = await executor._handlers["read_teams_bot_channel_messages"](
            team_id=_TEAM, channel_id=_CHANNEL, **kwargs
        )
    assert isinstance(result, str)
    return result


def _three_pages() -> tuple[_Graph, str, str]:
    """120 messages over three Graph pages of 50, 50 and 20, newest first."""
    link2 = f"{_BASE}?$top=50&$skiptoken=page2"
    link3 = f"{_BASE}?$top=50&$skiptoken=page3"
    first = [_msg(i, 28 - i // 10) for i in range(50)]
    second = [_msg(i, 28 - i // 10) for i in range(50, 100)]
    third = [_msg(i, 28 - i // 10) for i in range(100, 120)]
    graph = _Graph(
        {
            f"{_BASE}?$top=50": _page(first, link2),
            link2: _page(second, link3),
            link3: _page(third, None),
        }
    )
    return graph, link2, link3


@pytest.mark.asyncio
async def test_follows_next_link_across_pages() -> None:
    """Fails on main: one page only, nextLink ignored."""
    graph, link2, link3 = _three_pages()
    result = await _read(graph, max_messages=120)

    assert graph.urls == [f"{_BASE}?$top=50", link2, link3]
    assert "(msg_id: m0)" in result
    assert "(msg_id: m119)" in result
    assert "returned 120, scanned 120" in result
    assert "end of the requested history" in result


@pytest.mark.asyncio
async def test_cursor_resumes_where_the_read_stopped() -> None:
    graph, link2, _ = _three_pages()
    first = await _read(graph, max_messages=70)

    assert "returned 70" in first
    assert "(msg_id: m69)" in first
    assert "(msg_id: m70)" not in first
    cursor = first.split("cursor='", 1)[1].split("'", 1)[0]
    assert cursor == f"20:{link2}"

    second = await _read(graph, max_messages=70, cursor=cursor)
    assert "(msg_id: m69)" not in second
    assert "(msg_id: m70)" in second
    assert "(msg_id: m119)" in second
    assert "returned 50" in second


@pytest.mark.asyncio
async def test_count_above_the_graph_page_is_clamped() -> None:
    graph = _Graph({f"{_BASE}?$top=50": _page([_msg(1, 20)], None)})
    await _read(graph, count=200)

    assert graph.urls == [f"{_BASE}?$top=50"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "cursor",
    [
        "0:https://evil.example.com/v1.0/teams/team-1/channels/19:chan@thread.tacv2/messages",
        f"0:{GRAPH_API}/teams/team-2/channels/{_CHANNEL}/messages?$skiptoken=x",
        f"0:{GRAPH_API}/teams/{_TEAM}/channels/19:other@thread.tacv2/messages",
        f"0:{GRAPH_API}/teams/{_TEAM}/channels/{_CHANNEL}/messages/m1/replies",
        f"0:{GRAPH_API}/teams/{_TEAM}%2Fchannels/x/channels/{_CHANNEL}/messages",
        f"0:http://graph.microsoft.com/v1.0/teams/{_TEAM}/channels/{_CHANNEL}/messages",
        "not-a-cursor",
    ],
)
async def test_cursor_for_another_host_team_or_channel_is_refused(cursor: str) -> None:
    graph = _Graph({})
    result = await _read(graph, cursor=cursor)

    assert result.startswith("Error: Invalid cursor")
    assert graph.urls == []


@pytest.mark.asyncio
async def test_next_link_to_another_channel_is_not_followed() -> None:
    evil = f"{GRAPH_API}/teams/{_TEAM}/channels/19:other@thread.tacv2/messages"
    graph = _Graph({f"{_BASE}?$top=15": _page([_msg(1, 20)], evil)})
    result = await _read(graph)

    assert graph.urls == [f"{_BASE}?$top=15"]
    assert "(msg_id: m1)" in result
    assert "history incomplete" in result
    assert "end of the requested history" not in result


@pytest.mark.asyncio
async def test_since_reaches_messages_older_than_the_first_page() -> None:
    graph, _, _ = _three_pages()
    result = await _read(graph, since="2026-11-19T00:00:00Z", max_messages=500)

    # Days 28 down to 19 are messages m0..m99; m100+ (day 18) are older.
    assert "(msg_id: m99)" in result
    assert "(msg_id: m100)" not in result
    assert "returned 100" in result


@pytest.mark.asyncio
async def test_since_stops_paging_at_a_page_entirely_older() -> None:
    link2 = f"{_BASE}?$top=50&$skiptoken=page2"
    link3 = f"{_BASE}?$top=50&$skiptoken=page3"
    graph = _Graph(
        {
            f"{_BASE}?$top=50": _page([_msg(1, 25)], link2),
            link2: _page([_msg(2, 5)], link3),
            link3: _page([_msg(3, 4)], None),
        }
    )
    result = await _read(graph, since="2026-11-10T00:00:00Z")

    assert graph.urls == [f"{_BASE}?$top=50", link2]
    assert "(msg_id: m1)" in result
    assert "(msg_id: m2)" not in result


@pytest.mark.asyncio
async def test_until_drops_newer_messages() -> None:
    graph = _Graph({f"{_BASE}?$top=50": _page([_msg(1, 25), _msg(2, 15), _msg(3, 5)], None)})
    result = await _read(graph, until="2026-11-20T00:00:00Z")

    assert "(msg_id: m1)" not in result
    assert "(msg_id: m2)" in result
    assert "(msg_id: m3)" in result


@pytest.mark.asyncio
async def test_query_keeps_matching_messages_and_states_the_scanned_count() -> None:
    link2 = f"{_BASE}?$top=50&$skiptoken=page2"
    graph = _Graph(
        {
            f"{_BASE}?$top=50": _page([_msg(1, 25, "Release <b>Plan</b> draft"), _msg(2, 24, "lunch")], link2),
            link2: _page([_msg(3, 23, "the release plan is out"), _msg(4, 22)], None),
        }
    )
    result = await _read(graph, query="release plan")

    assert "(msg_id: m1)" in result
    assert "(msg_id: m3)" in result
    assert "(msg_id: m2)" not in result
    assert "(msg_id: m4)" not in result
    assert "Release Plan draft" in result
    assert "returned 2, scanned 4" in result


@pytest.mark.asyncio
async def test_read_whitelist_still_applies() -> None:
    executor = _executor(read_channels=[{"id": f"{_TEAM}:19:allowed@thread.tacv2"}])
    graph = _Graph({})
    result = await _read(graph, executor=executor, max_messages=100)

    assert result.startswith("Access denied")
    assert graph.urls == []


@pytest.mark.asyncio
async def test_invalid_since_is_a_tool_error() -> None:
    graph = _Graph({})
    result = await _read(graph, since="last week")

    assert result.startswith("Error: Invalid ISO 8601 datetime")
    assert graph.urls == []
