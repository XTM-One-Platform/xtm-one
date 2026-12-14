# SPDX-License-Identifier: Apache-2.0
"""manage_openaev_inject list pages with offset and states the total (xtm-one #4902).

The list read page 0 only, capped at 50 rows, ignored offset and headed the
answer with the row count, so a scenario of 52 injects read as 50 with no
sign of the cut. It now pages with offset and heads the answer with the
window and OpenAEV's totalElements.
"""

from __future__ import annotations

import pytest

from app.integrations.providers.openaev import build_tools
from app.tools.base import CallableToolExecutor, ToolCall

TOKEN = "https://demo.openaev.io||test-token"


class _Resp:
    def __init__(self, data):
        self._data = data

    def json(self):
        return self._data


class _Api:
    """A scenario holding ``count`` injects, served by the paged simple search."""

    def __init__(self, count: int) -> None:
        self.rows = [
            {"inject_id": f"i{n}", "inject_title": f"inject {n}", "inject_enabled": n % 2 == 0}
            for n in range(1, count + 1)
        ]
        self.bodies: list[dict] = []

    async def __call__(self, base_url, headers, method, path, action, **kw):
        if method == "get":  # the full read of a disabled row (#5478): no superseded line here
            return _Resp({"inject_id": path.rsplit("/", 1)[-1], "inject_description": ""}), None
        assert (method, path) == ("post", "/api/scenarios/s1/injects/simple"), path
        body = kw["json"]
        self.bodies.append(body)
        start = body["page"] * body["size"]
        return _Resp({"content": self.rows[start : start + body["size"]], "totalElements": len(self.rows)}), None


async def _list(monkeypatch: pytest.MonkeyPatch, count: int, **arguments) -> tuple[str, _Api]:
    from app.integrations.providers.openaev import injects

    api = _Api(count)
    monkeypatch.setattr(injects, "_api", api)
    executor = CallableToolExecutor()
    build_tools(TOKEN, executor)
    result = await executor.execute_tool(
        ToolCall(
            id="c1",
            name="manage_openaev_inject",
            arguments={"action": "list", "scope": "scenario", "parent_id": "s1", **arguments},
        )
    )
    assert not result.is_error, result.content
    return result.content, api


async def test_first_page_names_the_total_and_the_next_offset(monkeypatch: pytest.MonkeyPatch) -> None:
    content, _ = await _list(monkeypatch, 52, limit=100)
    lines = content.splitlines()
    assert lines[0] == "Injects 1-50 of 52, offset=50 for the next page:"
    assert len(lines) == 51
    assert "(id: i50)" in lines[-1]


async def test_offset_reads_the_last_rows(monkeypatch: pytest.MonkeyPatch) -> None:
    content, api = await _list(monkeypatch, 52, limit=50, offset=50)
    lines = content.splitlines()
    assert lines[0] == "Injects 51-52 of 52:"
    assert [line.split("(id: ")[1].split(")")[0] for line in lines[1:]] == ["i51", "i52"]
    assert api.bodies[0]["page"] == 1


async def test_offset_not_on_a_page_boundary_spans_two_pages(monkeypatch: pytest.MonkeyPatch) -> None:
    content, api = await _list(monkeypatch, 52, limit=20, offset=30)
    lines = content.splitlines()
    assert lines[0] == "Injects 31-50 of 52, offset=50 for the next page:"
    assert "(id: i31)" in lines[1] and "(id: i50)" in lines[-1]
    assert [b["page"] for b in api.bodies] == [1, 2]


async def test_a_small_scenario_keeps_one_page_with_its_total(monkeypatch: pytest.MonkeyPatch) -> None:
    content, api = await _list(monkeypatch, 3)
    lines = content.splitlines()
    assert lines[0] == "Injects 1-3 of 3:"
    assert len(lines) == 4
    assert api.bodies == [{"page": 0, "size": 20}]


async def test_an_offset_past_the_end_says_so(monkeypatch: pytest.MonkeyPatch) -> None:
    content, _ = await _list(monkeypatch, 52, limit=50, offset=100)
    assert content == "offset 100 is past the last inject: 52 inject(s) in all."
