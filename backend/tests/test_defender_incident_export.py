"""list_defender_incidents as an audit export (#2949): Graph paging followed up
to ``count``, a creation-date window in ``$filter``, ``output="json"`` with the
Graph objects unmodified, a page token to resume, one retry on a timed-out
page; get_defender_incident shows ``resolvedDateTime``.
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from app.integrations.providers import defender as df
from app.tools.base import CallableToolExecutor, ToolCall

_URL = "https://graph.microsoft.com/v1.0/security/incidents"
_TIMEOUT = (
    "Error: Microsoft Defender request timed out while trying to list incidents. The service may be slow or overloaded."
)


class _Resp:
    def __init__(self, payload: dict[str, Any]):
        self._payload = payload

    def json(self) -> dict[str, Any]:
        return self._payload


def _incident(n: int, **extra: Any) -> dict[str, Any]:
    return {
        "id": str(n),
        "displayName": f"Incident {n}",
        "severity": "high",
        "status": "active",
        "createdDateTime": f"2026-11-{(n % 28) + 1:02d}T10:00:00.1234567Z",
        "customTags": [],
        "comments": [],
        **extra,
    }


class _Graph:
    """Answers each GET with the next scripted (payload | error) entry and records the call."""

    def __init__(self, answers: list[dict[str, Any] | str]):
        self.answers = list(answers)
        self.calls: list[dict[str, Any]] = []

    async def __call__(self, _client, method, url, provider, op, **kwargs):
        self.calls.append({"method": method, "url": url, **kwargs})
        answer = self.answers.pop(0)
        if isinstance(answer, str):
            return None, answer
        return _Resp(answer), None


def _pages(total: int, size: int = 50) -> list[dict[str, Any]]:
    items = [_incident(n) for n in range(total)]
    pages = []
    for start in range(0, total, size):
        page: dict[str, Any] = {"value": items[start : start + size]}
        if start + size < total:
            page["@odata.nextLink"] = f"{_URL}?$skiptoken=p{start + size}"
        pages.append(page)
    return pages


async def _run(monkeypatch, graph: _Graph, name: str, **arguments: Any):
    monkeypatch.setattr(df, "safe_request", graph)

    async def _token(*_a, **_k):
        return "dummy-token"

    monkeypatch.setattr(df, "_get_token", _token)
    executor = CallableToolExecutor()
    df.build_tools(token="tenant||client||secret", executor=executor)
    return await executor.execute_tool(ToolCall(id="call-1", name=name, arguments=arguments))


@pytest.mark.asyncio
async def test_json_export_follows_next_links_and_returns_graph_objects_unmodified(monkeypatch):
    pages = _pages(150)
    expected = [inc for page in pages for inc in page["value"]]
    graph = _Graph(pages)
    kept: dict[str, Any] = {}
    real_keep = df.keep_file

    async def _keep(persist, ctx, name, data, content_type):
        kept.update(name=name, data=data, content_type=content_type)
        return await real_keep(persist, ctx, name, data, content_type)

    monkeypatch.setattr(df, "keep_file", _keep)
    # Past the inline budget the export is kept as a file.
    monkeypatch.setattr(df, "_INCIDENTS_JSON_INLINE_CHARS", 1_000)

    result = await _run(
        monkeypatch,
        graph,
        "list_defender_incidents",
        created_after="2026-10-30",
        count=150,
        output="json",
    )

    assert not result.is_error
    # 150 objects are over the inline budget: the answer hands over a file.
    assert "150 incident(s)" in result.content
    assert len(graph.calls) == 3
    first = graph.calls[0]
    assert first["url"] == _URL
    assert first["params"]["$filter"] == "createdDateTime ge 2026-10-30T00:00:00Z"
    assert first["params"]["$top"] == 50
    # The next pages are the nextLinks as Graph wrote them, no params re-added.
    assert graph.calls[1]["url"] == f"{_URL}?$skiptoken=p50"
    assert "params" not in graph.calls[1]
    assert graph.calls[2]["url"] == f"{_URL}?$skiptoken=p100"
    assert "file_id=" in result.content
    # The kept file holds the Graph objects as received.
    assert kept["name"] == "defender-incidents.json"
    assert kept["content_type"] == "application/json"
    exported = json.loads(kept["data"])
    assert exported["value"] == expected
    assert exported["count"] == 150
    assert exported["next_page"] is None


@pytest.mark.asyncio
async def test_small_json_export_is_inline_and_identical(monkeypatch):
    pages = _pages(60)
    expected = [inc for page in pages for inc in page["value"]][:30]
    graph = _Graph(pages)

    result = await _run(monkeypatch, graph, "list_defender_incidents", count=30, output="json")

    assert not result.is_error
    body = json.loads(result.content)
    assert body["value"] == expected
    assert body["count"] == 30
    assert len(graph.calls) == 1


@pytest.mark.asyncio
async def test_count_stops_paging_and_answers_the_page_token(monkeypatch):
    graph = _Graph(_pages(200))

    result = await _run(monkeypatch, graph, "list_defender_incidents", count=100, output="json")

    body = json.loads(result.content)
    assert len(graph.calls) == 2
    assert body["count"] == 100
    assert body["next_page"] == f"{_URL}?$skiptoken=p100"


@pytest.mark.asyncio
async def test_page_token_resumes_from_the_next_link(monkeypatch):
    graph = _Graph([{"value": [_incident(7)]}])

    result = await _run(
        monkeypatch, graph, "list_defender_incidents", page_token=f"{_URL}?$skiptoken=p100", output="json"
    )

    assert not result.is_error
    assert graph.calls[0]["url"] == f"{_URL}?$skiptoken=p100"
    assert "params" not in graph.calls[0]
    assert json.loads(result.content)["value"] == [_incident(7)]


@pytest.mark.asyncio
async def test_page_token_from_another_host_is_refused(monkeypatch):
    graph = _Graph([])

    result = await _run(
        monkeypatch, graph, "list_defender_incidents", page_token="https://evil.example/security/incidents?x=1"
    )

    assert "page_token must be" in result.content
    assert graph.calls == []


@pytest.mark.asyncio
async def test_severity_and_window_join_in_one_escaped_filter(monkeypatch):
    graph = _Graph([{"value": []}])

    await _run(
        monkeypatch,
        graph,
        "list_defender_incidents",
        severity="high",
        assigned_to="O'Brien",
        created_after="2026-10-30T08:00:00+02:00",
        created_before="2026-11-29",
    )

    assert graph.calls[0]["params"]["$filter"] == (
        "severity eq 'high' and assignedTo eq 'O''Brien' and "
        "createdDateTime ge 2026-10-30T06:00:00Z and createdDateTime le 2026-11-29T00:00:00Z"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", ["yesterday", "2026-13-01", "2026-10-30' or 1 eq 1"])
async def test_a_date_that_is_not_iso_is_refused_before_any_call(monkeypatch, bad):
    graph = _Graph([])

    result = await _run(monkeypatch, graph, "list_defender_incidents", created_after=bad)

    assert "created_after must be an ISO 8601" in result.content
    assert graph.calls == []


@pytest.mark.asyncio
async def test_an_inverted_window_is_refused(monkeypatch):
    graph = _Graph([])

    result = await _run(
        monkeypatch, graph, "list_defender_incidents", created_after="2026-11-29", created_before="2026-10-30"
    )

    assert "later than created_before" in result.content
    assert graph.calls == []


@pytest.mark.asyncio
async def test_default_call_keeps_todays_text(monkeypatch):
    page = {"value": [_incident(1)], "@odata.nextLink": f"{_URL}?$skiptoken=p50"}
    graph = _Graph([page])

    result = await _run(monkeypatch, graph, "list_defender_incidents")

    assert graph.calls[0]["params"] == {"$top": 25, "$orderby": "createdDateTime desc"}
    assert len(graph.calls) == 1
    expected = df.format_entity_list(
        [_incident(1)],
        lambda inc: (
            f"  {df._sev('high')} #1 [high] {df._st('active')} active — Incident 1\n"
            f"    Assigned: Unassigned | Classification: N/A | Tags: — | Created: 2026-11-02T10:00:00"
        ),
        noun="incident",
    )
    assert result.content == expected
    assert "page_token" not in result.content


@pytest.mark.asyncio
async def test_a_timed_out_page_is_tried_once_more(monkeypatch):
    graph = _Graph([_TIMEOUT, {"value": [_incident(1)]}])

    result = await _run(monkeypatch, graph, "list_defender_incidents", output="json")

    assert len(graph.calls) == 2
    assert json.loads(result.content)["count"] == 1


@pytest.mark.asyncio
async def test_two_timeouts_answer_the_error(monkeypatch):
    graph = _Graph([_TIMEOUT, _TIMEOUT])

    result = await _run(monkeypatch, graph, "list_defender_incidents", severity="high")

    assert "timed out" in result.content
    assert len(graph.calls) == 2


@pytest.mark.asyncio
async def test_a_failure_after_the_first_page_says_where_to_resume(monkeypatch):
    first = {"value": [_incident(n) for n in range(50)], "@odata.nextLink": f"{_URL}?$skiptoken=p50"}
    graph = _Graph([first, "Error: Microsoft Defender server error (500) while trying to list incidents."])

    result = await _run(monkeypatch, graph, "list_defender_incidents", count=100)

    assert "50 incident(s) were read before the failure" in result.content
    assert f"page_token={_URL}?$skiptoken=p50" in result.content


@pytest.mark.asyncio
async def test_get_incident_shows_resolved_time(monkeypatch):
    inc = _incident(
        9,
        status="resolved",
        lastUpdateDateTime="2026-11-20T09:00:00Z",
        resolvedDateTime="2026-11-20T08:30:00.5Z",
    )
    graph = _Graph([inc])

    result = await _run(monkeypatch, graph, "get_defender_incident", incident_id="9", include_alerts=False)

    assert "Resolved: 2026-11-20T08:30:00" in result.content


@pytest.mark.asyncio
async def test_get_incident_without_resolved_time_is_unchanged(monkeypatch):
    graph = _Graph([_incident(9, lastUpdateDateTime="2026-11-20T09:00:00Z")])

    result = await _run(monkeypatch, graph, "get_defender_incident", incident_id="9", include_alerts=False)

    assert "Resolved:" not in result.content
    assert "Last update: 2026-11-20T09:00:00" in result.content
