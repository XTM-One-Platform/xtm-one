"""OpenAEV list reads page and sort past the 50-row cap (#5023).

``search_openaev_assets`` clamped ``limit`` to 50 and never sent ``page`` or
``sorts``, so a filter matching more than 50 endpoints could not be read whole.
These tests pin:

* ``_search_body`` puts ``page`` and ``sorts`` in the request body;
* 150 matching endpoints read with ``limit=50`` on pages 0, 1, 2 sorted by
  ``asset_id`` come back as 150 distinct ids in ascending order, each page names
  the next one and the third says no more pages;
* a call without ``page`` or ``sort`` keeps its request body and answer format;
* a malformed sort is refused before any request;
* the asset group and security platform ``list`` actions page the same way.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import patch

import httpx
import pytest

from app.integrations.providers.openaev import assets as assets_mod
from app.integrations.providers.openaev._common import _headers, _search_body
from app.integrations.providers.openaev.core import register_core
from app.tools.base import CallableToolExecutor, ToolCall

BASE = "https://demo.openaev.io"

ENDPOINTS = [{"asset_id": f"a{n:03d}", "asset_name": f"host-{n}", "asset_type": "Endpoint"} for n in range(150)]
GROUPS = [{"asset_group_id": f"g{n:03d}", "asset_group_name": f"group-{n}"} for n in range(60)]


def _server(sent: list[dict[str, Any]], rows: list[dict[str, Any]]):
    """A Spring page server: sorts the rows by the first ``sorts`` entry, then slices."""

    async def _fake_request(self: httpx.AsyncClient, method: str, url: Any, **kwargs: Any) -> httpx.Response:
        request = httpx.Request(method, str(url))
        body = kwargs.get("json") or {}
        sent.append({"path": httpx.URL(str(url)).path, "json": body})
        ordered = list(rows)
        for sort in reversed(body.get("sorts") or []):
            ordered.sort(key=lambda r, p=sort["property"]: str(r.get(p, "")), reverse=sort["direction"] == "DESC")
        if not body.get("sorts"):
            ordered = list(reversed(ordered))  # an unsorted server answers in no useful order
        page, size = body.get("page", 0), body.get("size", 20)
        content = ordered[page * size : (page + 1) * size]
        return httpx.Response(200, request=request, json={"content": content, "totalElements": len(rows)})

    return _fake_request


async def _call(executor: CallableToolExecutor, name: str, arguments: dict[str, Any], server) -> str:
    with patch.object(httpx.AsyncClient, "request", server):
        result = await executor.execute_tool(ToolCall(id="1", name=name, arguments=arguments))
    return result.content


def _core() -> CallableToolExecutor:
    executor = CallableToolExecutor()
    register_core(BASE, _headers("token"), executor)
    return executor


def _assets() -> CallableToolExecutor:
    executor = CallableToolExecutor()
    assets_mod.register(BASE, _headers("token"), executor)
    return executor


def test_search_body_carries_page_and_sorts() -> None:
    sorts = [{"property": "asset_id", "direction": "ASC"}]
    body = _search_body(page=2, size=50, sorts=sorts)
    assert body["page"] == 2
    assert body["size"] == 50
    assert body["sorts"] == sorts
    assert "sorts" not in _search_body(page=0, size=20)


@pytest.mark.asyncio
async def test_three_pages_of_fifty_read_every_endpoint_once_in_order() -> None:
    executor = _core()
    sent: list[dict[str, Any]] = []
    server = _server(sent, ENDPOINTS)
    answers = [
        await _call(executor, "search_openaev_assets", {"limit": 50, "page": p, "sort": "asset_id"}, server)
        for p in range(3)
    ]

    ids = [line.split("ID: ", 1)[1] for a in answers for line in a.splitlines() if line.startswith("  ID: ")]
    assert len(ids) == 150
    assert len(set(ids)) == 150
    assert ids == sorted(ids)
    assert [s["json"]["page"] for s in sent] == [0, 1, 2]
    assert all(s["json"]["sorts"] == [{"property": "asset_id", "direction": "ASC"}] for s in sent)
    assert "Page 1 of 3 (page=0), showing 1-50 of 150. Next: page=1." in answers[0]
    assert "Page 2 of 3 (page=1), showing 51-100 of 150. Next: page=2." in answers[1]
    assert "Page 3 of 3 (page=2), showing 101-150 of 150. No more pages." in answers[2]


@pytest.mark.asyncio
async def test_page_alone_sorts_on_asset_id_and_past_the_end_is_said() -> None:
    executor = _core()
    sent: list[dict[str, Any]] = []
    server = _server(sent, ENDPOINTS)
    await _call(executor, "search_openaev_assets", {"limit": 50, "page": 0}, server)
    assert sent[0]["json"]["sorts"] == [{"property": "asset_id", "direction": "ASC"}]

    past = await _call(executor, "search_openaev_assets", {"limit": 50, "page": 5}, server)
    assert "past the last one" in past
    assert "150" in past


@pytest.mark.asyncio
async def test_another_sort_key_keeps_asset_id_as_the_tie_break() -> None:
    executor = _core()
    sent: list[dict[str, Any]] = []
    await _call(executor, "search_openaev_assets", {"limit": 10, "sort": "asset_name:desc"}, _server(sent, ENDPOINTS))
    assert sent[0]["json"]["sorts"] == [
        {"property": "asset_name", "direction": "DESC"},
        {"property": "asset_id", "direction": "ASC"},
    ]


@pytest.mark.asyncio
async def test_without_page_or_sort_the_call_is_unchanged() -> None:
    executor = _core()
    sent: list[dict[str, Any]] = []
    answer = await _call(executor, "search_openaev_assets", {"limit": 100}, _server(sent, ENDPOINTS))
    body = sent[0]["json"]
    assert body["page"] == 0
    assert body["size"] == 50
    assert "sorts" not in body
    assert answer.startswith("Found 150 assets, showing 50:")
    assert "Page " not in answer


@pytest.mark.asyncio
@pytest.mark.parametrize("sort", ["asset id", "asset_id:up", "Asset-Id"])
async def test_a_malformed_sort_is_refused_before_any_request(sort: str) -> None:
    executor = _core()
    sent: list[dict[str, Any]] = []
    answer = await _call(executor, "search_openaev_assets", {"sort": sort}, _server(sent, ENDPOINTS))
    assert sent == []
    assert "is invalid" in answer


@pytest.mark.asyncio
async def test_asset_group_list_pages_and_sorts() -> None:
    executor = _assets()
    sent: list[dict[str, Any]] = []
    server = _server(sent, GROUPS)
    first = await _call(executor, "manage_openaev_asset_group", {"action": "list", "limit": 50, "page": 0}, server)
    second = await _call(executor, "manage_openaev_asset_group", {"action": "list", "limit": 50, "page": 1}, server)
    assert sent[0]["json"]["sorts"] == [{"property": "asset_group_id", "direction": "ASC"}]
    assert "(id: g000)" in first
    assert "(id: g050)" in second
    assert "Page 1 of 2 (page=0), showing 1-50 of 60. Next: page=1." in first
    assert "Page 2 of 2 (page=1), showing 51-60 of 60. No more pages." in second

    sent.clear()
    plain = await _call(executor, "manage_openaev_asset_group", {"action": "list"}, server)
    assert "sorts" not in sent[0]["json"]
    assert "Page " not in plain


@pytest.mark.asyncio
async def test_security_platform_list_pages() -> None:
    executor = _assets()
    sent: list[dict[str, Any]] = []
    rows = [{"asset_id": f"s{n:02d}", "asset_name": f"edr-{n}", "security_platform_type": "EDR"} for n in range(30)]
    answer = await _call(
        executor, "manage_openaev_security_platform", {"action": "list", "limit": 20, "page": 1}, _server(sent, rows)
    )
    assert sent[0]["json"]["page"] == 1
    assert sent[0]["json"]["sorts"] == [{"property": "asset_id", "direction": "ASC"}]
    assert "security_platform_id: s20" in answer
    assert "Page 2 of 2 (page=1), showing 21-30 of 30. No more pages." in answer
