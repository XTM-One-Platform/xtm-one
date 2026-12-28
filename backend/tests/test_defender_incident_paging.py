"""list_defender_incidents paging (#5094) and its retry of a Graph 500 (#5095).

#5094: a call cut inside a page resumes at the first row it did not return,
asks no more than its count nor the token's $top, and never answers a
$skiptoken page's own link after cutting it. #5095: a page answering 500 is
tried once more, then once without $expand=alerts at a smaller $top.
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any
from urllib.parse import parse_qsl, urlsplit

import pytest

from app.integrations.providers import defender as df
from app.tools.base import CallableToolExecutor, ToolCall, timing_tool_call

_URL = "https://graph.microsoft.com/v1.0/security/incidents"
_500 = "Error: Microsoft Defender server error (500) while trying to list incidents."


class _Resp:
    def __init__(self, payload: dict[str, Any]):
        self._payload = payload

    def json(self) -> dict[str, Any]:
        return self._payload


def _incident(n: int) -> dict[str, Any]:
    return {"id": str(n), "displayName": f"Incident {n}", "severity": "high", "status": "active"}


class _SkipGraph:
    """A tenant of *total* incidents served by $top and $skip, never with a nextLink."""

    def __init__(self, total: int, page_cap: int = 50):
        self.items = [_incident(n) for n in range(total)]
        self.page_cap = page_cap
        self.calls: list[dict[str, Any]] = []

    async def __call__(self, _client, method, url, provider, op, **kwargs):
        self.calls.append({"url": url, **kwargs})
        query = dict(parse_qsl(urlsplit(url).query))
        query.update({k: str(v) for k, v in (kwargs.get("params") or {}).items()})
        top = min(int(query.get("$top", self.page_cap)), self.page_cap)
        skip = int(query.get("$skip", 0))
        return _Resp({"value": self.items[skip : skip + top]}), None


class _Scripted:
    def __init__(self, answers: list[dict[str, Any] | str]):
        self.answers = list(answers)
        self.calls: list[dict[str, Any]] = []

    async def __call__(self, _client, method, url, provider, op, **kwargs):
        self.calls.append({"url": url, **kwargs})
        answer = self.answers.pop(0)
        if isinstance(answer, str):
            return None, answer
        return _Resp(answer), None


@pytest.fixture(autouse=True)
def _no_retry_wait(monkeypatch):
    monkeypatch.setattr(df, "_INCIDENTS_RETRY_DELAY", 0.0)


async def _call(monkeypatch, graph: Any, **arguments: Any):
    monkeypatch.setattr(df, "safe_request", graph)

    async def _token(*_a, **_k):
        return "dummy-token"

    monkeypatch.setattr(df, "_get_token", _token)
    executor = CallableToolExecutor()
    df.build_tools(token="tenant||client||secret", executor=executor)
    result = await executor.execute_tool(ToolCall(id="c", name="list_defender_incidents", arguments=arguments))
    return json.loads(result.content)


def _query(url: str) -> dict[str, str]:
    return dict(parse_qsl(urlsplit(url).query))


@pytest.mark.asyncio
async def test_resuming_a_window_returns_every_incident_once(monkeypatch):
    """#5094: 60 incidents on $skip pages of 20, a first call of 20 then resumes of 25."""
    graph = _SkipGraph(60, page_cap=20)
    body = await _call(
        monkeypatch, graph, created_after="2026-12-01", created_before="2026-12-04", count=20, output="json"
    )
    seen = [inc["id"] for inc in body["value"]]
    assert len(seen) == 20
    calls = 1
    while body["next_page"] and calls < 10:
        body = await _call(monkeypatch, graph, page_token=body["next_page"], count=25, output="json")
        assert body["count"] <= 25
        seen += [inc["id"] for inc in body["value"]]
        calls += 1
    assert seen == [str(n) for n in range(60)]
    # No request asks for more than the token's own $top.
    assert all(int(_query(c["url"]).get("$top", c.get("params", {}).get("$top", 0))) <= 20 for c in graph.calls)


@pytest.mark.asyncio
async def test_a_token_resumed_with_its_own_count_returns_at_most_its_top(monkeypatch):
    graph = _SkipGraph(100)
    token = f"{_URL}?%24top=20&%24filter=createdDateTime+ge+2026-12-01T00%3A00%3A00Z&%24skip=20"

    body = await _call(monkeypatch, graph, page_token=token, count=20, output="json")

    assert body["count"] == 20
    assert [inc["id"] for inc in body["value"]] == [str(n) for n in range(20, 40)]
    assert _query(graph.calls[0]["url"])["$top"] == "20"
    assert _query(body["next_page"])["$skip"] == "40"
    assert _query(body["next_page"])["$top"] == "20"


@pytest.mark.asyncio
async def test_a_cut_inside_a_skip_page_resumes_at_the_first_row_not_returned(monkeypatch):
    # Graph ignores the smaller $top and answers a full page of 50.
    graph = _Scripted([{"value": [_incident(n) for n in range(50)]}])

    body = await _call(monkeypatch, graph, created_after="2026-12-01", count=30, output="json")

    assert body["count"] == 30
    assert body["more_on_last_page"] is True
    assert _query(body["next_page"])["$skip"] == "30"


@pytest.mark.asyncio
async def test_a_cut_inside_a_next_link_page_never_answers_that_page_link(monkeypatch):
    graph = _Scripted(
        [
            {"value": [_incident(n) for n in range(20)], "@odata.nextLink": f"{_URL}?$skiptoken=p20"},
            {"value": [_incident(n) for n in range(20, 40)], "@odata.nextLink": f"{_URL}?$skiptoken=p40"},
        ]
    )

    body = await _call(monkeypatch, graph, created_after="2026-12-01", count=30, output="json")

    # The opaque page is returned whole and its own link is answered, never the one just read.
    assert body["next_page"] != f"{_URL}?$skiptoken=p20"
    assert [inc["id"] for inc in body["value"]] == [str(n) for n in range(40)]
    assert body["next_page"] == f"{_URL}?$skiptoken=p40"


@pytest.mark.asyncio
async def test_a_500_then_200_returns_the_incidents_with_no_error(monkeypatch):
    graph = _Scripted([_500, {"value": [_incident(1)]}, {"value": []}])

    body = await _call(monkeypatch, graph, created_after="2026-12-01", output="json")

    assert body["count"] == 1
    assert "error" not in body
    assert "alerts_not_expanded" not in body


@pytest.mark.asyncio
async def test_two_500s_with_expand_then_a_lighter_page_says_alerts_were_not_expanded(monkeypatch):
    graph = _Scripted([_500, _500, {"value": [_incident(n) for n in range(10)]}, {"value": []}])

    body = await _call(monkeypatch, graph, created_after="2026-12-01", count=50, output="json")

    assert graph.calls[0]["params"]["$expand"] == "alerts"
    light = _query(graph.calls[2]["url"])
    assert "$expand" not in light
    assert light["$top"] == "10"
    assert light["$skip"] == "0"
    assert body["count"] == 10
    assert body["alerts_not_expanded"] == [str(n) for n in range(10)]
    assert "error" not in body


@pytest.mark.asyncio
async def test_the_page_after_a_lighter_read_keeps_expand_alerts(monkeypatch):
    """#5095 review: a lighter page's own nextLink lacks $expand; the next page asks with it."""
    light_link = f"{_URL}?%24top=10&%24skip=10"
    graph = _Scripted(
        [
            _500,
            _500,
            {"value": [_incident(n) for n in range(10)], "@odata.nextLink": light_link},
            {"value": [_incident(n) for n in range(10, 20)]},
            {"value": []},
        ]
    )

    body = await _call(monkeypatch, graph, created_after="2026-12-01", count=50, output="json")

    following = _query(graph.calls[3]["url"])
    assert following["$expand"] == "alerts"
    assert following["$skip"] == "10"
    assert body["count"] == 20
    assert body["alerts_not_expanded"] == [str(n) for n in range(10)]


@pytest.mark.asyncio
async def test_three_500s_answer_the_partial_result_and_its_token(monkeypatch):
    first = {"value": [_incident(n) for n in range(50)]}
    graph = _Scripted([first, _500, _500, _500])

    body = await _call(monkeypatch, graph, created_after="2026-12-01", count=1000, output="json")

    assert len(graph.calls) == 4
    assert body["partial"] is True
    assert body["error"] == _500
    assert _query(body["next_page"])["$skip"] == "50"


@pytest.mark.asyncio
async def test_no_500_retry_past_the_call_deadline(monkeypatch):
    clock = {"now": 0.0}
    # The module's own clock, never an attribute of the shared time module (#7159).
    monkeypatch.setattr(df, "time", SimpleNamespace(monotonic=lambda: clock["now"]))
    monkeypatch.setattr(df, "_INCIDENTS_RETRY_DELAY", 5.0)
    calls: list[str] = []

    async def _graph(_client, method, url, provider, op, **kwargs):
        calls.append(url)
        clock["now"] += 18  # the 20 s budget of a 30 s call is nearly spent
        return None, _500

    with timing_tool_call(30):
        monkeypatch.setattr(df, "safe_request", _graph)

        async def _token(*_a, **_k):
            return "dummy-token"

        monkeypatch.setattr(df, "_get_token", _token)
        executor = CallableToolExecutor()
        df.build_tools(token="tenant||client||secret", executor=executor)
        result = await executor.execute_tool(
            ToolCall(id="c", name="list_defender_incidents", arguments={"created_after": "2026-12-01"})
        )

    # 2 s left is less than the retry wait: no second request, the resume line is kept.
    assert len(calls) == 1
    assert "server error (500)" in result.content
    assert "resume with page_token=" in result.content
