"""The Notion read tools print when a plain page last changed (#3152).

A plain page (parent a page or the workspace, not a database) had no edit
time in any read tool, so a weekly change-detection sweep over a page tree
could not tell which page changed. The page and block objects Notion already
returns carry ``last_edited_time``, ``last_edited_by`` and ``created_time``:
the tools now print them, with no extra request.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import patch

import httpx
import pytest

from app.integrations.providers.notion import build_tools
from app.integrations.providers.notion._common import _edit_stamp
from app.services.integration_tools import _SafeIntegrationExecutor

_PATCH = "app.integrations.providers.notion._common.safe_request"
_PAGE_ID = "11111111-1111-4111-8111-111111111111"
_PARENT_ID = "22222222-2222-4222-8222-222222222222"
_EDITOR_ID = "44444444-4444-4444-8444-444444444444"
_EDITED = "2026-11-27T09:15:00.000Z"
_CREATED = "2026-10-01T08:00:00.000Z"


def _handler(name: str) -> Any:
    executor = _SafeIntegrationExecutor()
    build_tools("fake-token", executor)
    return executor._handlers[name]


def _plain_page(**extra: Any) -> dict[str, Any]:
    page = {
        "object": "page",
        "id": _PAGE_ID,
        "url": f"https://www.notion.so/{_PAGE_ID}",
        "parent": {"type": "page_id", "page_id": _PARENT_ID},
        "created_time": _CREATED,
        "last_edited_time": _EDITED,
        "last_edited_by": {"object": "user", "id": _EDITOR_ID},
        "properties": {"title": {"id": "title", "type": "title", "title": [{"plain_text": "Contract policy"}]}},
    }
    page.update(extra)
    return page


class _Requests:
    """A fake ``safe_request`` answering from a URL map, counting the calls."""

    def __init__(self, routes: dict[str, dict[str, Any]]) -> None:
        self.routes = routes
        self.calls: list[str] = []

    async def __call__(
        self, _client: Any, method: str, url: str, _provider: str, _action: str, **_: Any
    ) -> tuple[httpx.Response, None]:
        self.calls.append(f"{method} {url}")
        for suffix, body in self.routes.items():
            if url.endswith(suffix):
                return httpx.Response(200, json=body), None
        raise AssertionError(f"Unexpected: {method} {url}")


def test_the_stamp_reads_the_object_alone() -> None:
    page = _plain_page()
    assert _edit_stamp(page) == f"Last edited: {_EDITED}"
    assert _edit_stamp(page, editor=True, created=True) == (
        f"Last edited: {_EDITED} by {_EDITOR_ID} | Created: {_CREATED}"
    )
    named = _plain_page(last_edited_by={"object": "user", "id": _EDITOR_ID, "name": "Ada Lovelace"})
    assert _edit_stamp(named, editor=True) == f"Last edited: {_EDITED} by Ada Lovelace"
    assert _edit_stamp({"id": "x"}) == ""
    assert _edit_stamp(None) == ""


@pytest.mark.asyncio
async def test_get_notion_page_prints_the_edit_time_and_editor_of_a_plain_page() -> None:
    requests = _Requests(
        {
            f"/pages/{_PAGE_ID}": _plain_page(),
            f"/blocks/{_PAGE_ID}/children": {"results": [], "has_more": False},
        }
    )
    with patch(_PATCH, new=requests):
        result = await _handler("get_notion_page")(page_id=_PAGE_ID)
    content = result.content if hasattr(result, "content") else result
    assert content.startswith("# Contract policy\n")
    assert f"Last edited: {_EDITED} by {_EDITOR_ID} | Created: {_CREATED}" in content
    assert len(requests.calls) == 2, "no extra request for the stamp"


@pytest.mark.asyncio
async def test_get_notion_page_properties_on_a_plain_page_keeps_the_explanation_and_adds_the_stamp() -> None:
    requests = _Requests({f"/pages/{_PAGE_ID}": _plain_page()})
    with patch(_PATCH, new=requests):
        result = await _handler("get_notion_page_properties")(page_id=_PAGE_ID)
    assert "is not inside a database (parent type: page_id)" in result
    assert f"Last edited: {_EDITED} by {_EDITOR_ID}" in result
    assert len(requests.calls) == 1


@pytest.mark.asyncio
async def test_get_notion_block_prints_the_edit_time() -> None:
    block = {
        "object": "block",
        "id": _PAGE_ID,
        "type": "child_page",
        "has_children": True,
        "child_page": {"title": "Contract policy"},
        "last_edited_time": _EDITED,
    }
    requests = _Requests({f"/blocks/{_PAGE_ID}": block})
    with patch(_PATCH, new=requests):
        result = await _handler("get_notion_block")(block_id=_PAGE_ID)
    content = result.content if hasattr(result, "content") else result
    assert f"Has children: True\nLast edited: {_EDITED}\nContent:" in content


@pytest.mark.asyncio
async def test_list_notion_children_prints_a_distinct_time_per_page_without_extra_requests() -> None:
    times = ["2026-11-20T10:00:00.000Z", "2026-11-25T11:00:00.000Z", "2026-11-29T12:00:00.000Z"]
    children = [
        {
            "object": "block",
            "id": f"child-{i}",
            "type": "child_page",
            "has_children": False,
            "child_page": {"title": f"Policy {i}"},
            "last_edited_time": t,
        }
        for i, t in enumerate(times)
    ]
    requests = _Requests(
        {
            f"/pages/{_PARENT_ID}": _plain_page(id=_PARENT_ID),
            f"/blocks/{_PARENT_ID}/children": {"results": children, "has_more": False},
            **{f"/blocks/child-{i}/children": {"results": [], "has_more": False} for i in range(3)},
        }
    )
    with patch(_PATCH, new=requests):
        result = await _handler("list_notion_children")(page_id=_PARENT_ID, max_depth=0)
    for i, t in enumerate(times):
        assert f"Policy {i}\n   ID: child-{i}\n   Last edited: {t}" in result
    # The page title read and one children read: the stamps cost nothing.
    assert len(requests.calls) == 2


@pytest.mark.asyncio
async def test_search_notion_prints_the_edit_time_per_result() -> None:
    requests = _Requests(
        {
            "/search": {"results": [_plain_page()], "has_more": False},
            # The content preview of the result reads its first blocks.
            f"/blocks/{_PAGE_ID}/children": {"results": [], "has_more": False},
        }
    )
    with patch(_PATCH, new=requests):
        result = await _handler("search_notion")(query="contract")
    assert f"Parent page: {_PARENT_ID}\n  Last edited: {_EDITED}" in result


@pytest.mark.asyncio
async def test_a_database_row_keeps_its_property_output() -> None:
    row = _plain_page(
        parent={"type": "data_source_id", "data_source_id": _PARENT_ID},
        properties={
            "Name": {"id": "title", "type": "title", "title": [{"plain_text": "Weekly recap"}]},
            "Status": {"id": "s1", "type": "select", "select": {"name": "Done"}},
        },
    )
    requests = _Requests({f"/pages/{_PAGE_ID}": row})
    with patch(_PATCH, new=requests):
        result = await _handler("get_notion_page_properties")(page_id=_PAGE_ID)
    assert result.startswith("# Properties for: Weekly recap\n")
    assert "Last edited" not in result
    assert "**Status** (select)" in result and "Done" in result
