"""A gate check on the tools that answer text: Loki logs, Jira search and count, a Notion database (#7083).

Each runs through ``run_activation_check`` over the real tool, with the source's
HTTP answer mocked. An empty source skips the run; anything the read does not
settle (an error, a partial page, an approximate count) lets it start.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

import httpx
import pytest

from app.api.v1.integration_catalog import build_dummy_token
from app.integrations.providers.grafana import _LOKI_LINE_CHARS, _LOKI_RECORDS_CHARS, _loki_records
from app.services.assignment_activation_check import run_activation_check, settled_by_part
from app.services.flow_runner import operation_data
from app.services.integration_tools import PROVIDER_TOOLS, _SafeIntegrationExecutor
from app.tools.base import CompositeToolExecutor, ToolCall, ToolResult

_NS = "1766912400000000000"


def _executor(provider: str) -> CompositeToolExecutor:
    inner = _SafeIntegrationExecutor()
    definitions = PROVIDER_TOOLS[provider](build_dummy_token(provider), inner, refresh_fn=lambda: None)
    composite = CompositeToolExecutor()
    composite.add_tools(definitions, inner)
    return composite


def _serve(monkeypatch: pytest.MonkeyPatch, answer: Callable[[str, dict], httpx.Response]) -> list[str]:
    calls: list[str] = []

    async def fake_request(self, method, url, **kwargs):
        path = httpx.URL(url).path
        calls.append(path)
        response = answer(path, kwargs.get("json") or {})
        response.request = httpx.Request(method, url)
        return response

    monkeypatch.setattr(httpx.AsyncClient, "request", fake_request)
    return calls


def _streams(*lines: str) -> dict:
    values = [[_NS, line] for line in lines]
    result = [{"stream": {"job": "api"}, "values": values}] if lines else []
    return {"status": "success", "data": {"resultType": "streams", "result": result}}


def _issue(key: str = "DEMO-1", **fields: Any) -> dict:
    return {"id": "10", "key": key, "fields": {"summary": "Broken", "status": {"name": "Open"}, **fields}}


def _row(page_id: str = "p1", **prop: Any) -> dict:
    status = {"type": "select", "select": {"name": "Late"}, **prop}
    return {"object": "page", "id": page_id, "url": f"https://notion.so/{page_id}", "properties": {"Status": status}}


def _jira(search: dict, count: Any = None) -> Callable[[str, dict], httpx.Response]:
    return lambda path, _body: httpx.Response(
        200, json={"count": count} if path.endswith("/approximate-count") else search
    )


def _notion(query: dict) -> Callable[[str, dict], httpx.Response]:
    def answer(path: str, _body: dict) -> httpx.Response:
        if path.endswith("/query"):
            return httpx.Response(200, json=query)
        if "/databases/" in path:
            return httpx.Response(200, json={"data_sources": [{"id": "ds-1"}]})
        if "/blocks/" in path:
            return httpx.Response(200, json={"results": [], "has_more": False})
        return httpx.Response(200, json=_row())

    return answer


_LOKI = ("grafana", "query_loki_logs", {"datasource_uid": "loki", "expr": '{job="api"}'})
_SEARCH = ("jira", "search_jira_issues", {"jql": "project = DEMO"})
_COUNT = ("jira", "count_jira_issues", {"jql": "project = DEMO"})
_NOTION = ("notion", "query_notion_database", {"database_id": "11111111-1111-1111-1111-111111111111"})

_CASES = [
    pytest.param(
        _LOKI,
        lambda *_: httpx.Response(200, json=_streams()),
        lambda *_: httpx.Response(200, json=_streams("boom")),
        id="loki",
    ),
    pytest.param(_SEARCH, _jira({"issues": []}), _jira({"issues": [_issue()]}), id="jira-search"),
    pytest.param(_COUNT, _jira({"issues": []}, 0), _jira({}, 3), id="jira-count"),
    pytest.param(
        _NOTION,
        _notion({"results": [], "has_more": False}),
        _notion({"results": [_row()], "has_more": False}),
        id="notion",
    ),
]


async def _check(tool: tuple[str, str, dict], condition: Any = "non_empty", **arguments: Any):
    provider, name, defaults = tool
    check = {"tool": name, "arguments": {**defaults, **arguments}, "condition": condition}
    return await run_activation_check(check, _executor(provider))


async def _call(tool: tuple[str, str, dict], **arguments: Any) -> ToolResult:
    provider, name, defaults = tool
    call = ToolCall(id="c1", name=name, arguments={**defaults, **arguments})
    return await _executor(provider).execute_tool(call)


# --- The four tools ---------------------------------------------------------


@pytest.mark.parametrize(("tool", "nothing", "something"), _CASES)
async def test_nothing_found_skips_and_something_found_runs(monkeypatch, tool, nothing, something):
    _serve(monkeypatch, nothing)
    skipped = await _check(tool)
    assert (skipped.passed, skipped.error) == (False, None)

    _serve(monkeypatch, something)
    started = await _check(tool)
    assert (started.passed, started.error) == (True, None)


@pytest.mark.parametrize(("tool", "nothing", "something"), _CASES)
async def test_a_source_that_refuses_lets_the_run_start(monkeypatch, tool, nothing, something):
    _serve(monkeypatch, lambda *_: httpx.Response(403, json={"message": "Forbidden"}))
    outcome = await _check(tool)
    assert outcome.passed
    assert outcome.error


@pytest.mark.parametrize(
    ("tool", "answer"),
    [
        pytest.param(_LOKI, lambda *_: httpx.Response(200, json={"status": "error", "data": {}}), id="loki"),
        pytest.param(_LOKI, lambda *_: httpx.Response(200, json={"data": {"result": []}}), id="loki-no-status"),
        pytest.param(_SEARCH, _jira({"errorMessages": ["x"]}), id="jira-search"),
        pytest.param(_COUNT, _jira({}, None), id="jira-count"),
        pytest.param(_NOTION, _notion({"object": "list"}), id="notion"),
    ],
)
async def test_an_answer_without_its_list_is_never_nothing_found(monkeypatch, tool, answer):
    _serve(monkeypatch, answer)
    outcome = await _check(tool)
    assert outcome.passed
    assert outcome.error


async def test_a_notion_query_of_no_row_reads_nothing(monkeypatch):
    _serve(monkeypatch, _notion({"results": [_row()], "has_more": False}))
    outcome = await _check(_NOTION, count=0)
    assert outcome.passed
    assert outcome.error


async def test_the_model_reads_the_same_text(monkeypatch):
    _serve(monkeypatch, lambda *_: httpx.Response(200, json=_streams()))
    assert (await _call(_LOKI)).content == "No log results found (Loki status: success)."
    _serve(monkeypatch, lambda *_: httpx.Response(200, json=_streams("boom")))
    text = (await _call(_LOKI)).content
    assert text.startswith('Stream: {job="api"}')
    assert text.endswith("Total: 1 log line(s) across 1 stream(s).")

    _serve(monkeypatch, _jira({"issues": []}, 0))
    assert (await _call(_SEARCH)).content == "No issues found for JQL: project = DEMO"
    assert (await _call(_COUNT)).content == "Approximately 0 issue(s) match: project = DEMO"
    _serve(monkeypatch, _jira({"issues": [_issue()], "nextPageToken": "t2"}))
    assert (await _call(_SEARCH)).content == (
        'Found 1 issue(s):\n\nDEMO-1: Broken\n  Status: Open\n\n\n[More results available - pass next_page_token="t2"]'
    )

    _serve(monkeypatch, _notion({"results": [], "has_more": False}))
    assert (await _call(_NOTION)).content == "No entries found in this database."


# --- An approximate count ---------------------------------------------------


async def test_a_wrong_zero_never_skips(monkeypatch):
    calls = _serve(monkeypatch, _jira({"issues": [_issue()]}, 0))
    outcome = await _check(_COUNT)
    assert (outcome.passed, outcome.error) == (True, None)
    assert [path.rsplit("/", 1)[1] for path in calls] == ["approximate-count", "jql"]


@pytest.mark.parametrize(
    "search",
    [
        httpx.Response(403, json={"message": "Forbidden"}),
        httpx.Response(200, json={"issues": [], "nextPageToken": "t2"}),
        httpx.Response(200, json={}),
    ],
    ids=["refused", "another-page", "no-list"],
)
async def test_a_zero_that_cannot_be_confirmed_lets_the_run_start(monkeypatch, search):
    _serve(
        monkeypatch,
        lambda path, _body: httpx.Response(200, json={"count": 0}) if path.endswith("count") else search,
    )
    outcome = await _check(_COUNT)
    assert outcome.passed
    assert outcome.error


async def test_an_estimate_above_zero_never_skips_an_empty_condition(monkeypatch):
    calls = _serve(monkeypatch, _jira({"issues": []}, 2))
    outcome = await _check(_COUNT, "empty")
    assert outcome.passed
    assert "approximate" in (outcome.error or "")
    assert len(calls) == 1  # only a 0 is confirmed


# --- A partial read ---------------------------------------------------------

_WANTS_FATAL = {"path": "$[*].line", "contains": "fatal"}
_WANTS_DONE = {"path": "$[*].status", "in": ["Done"]}
_WANTS_DONE_ROW = {"path": "$[*].properties.Status", "in": ["Done"]}


@pytest.mark.parametrize(
    ("tool", "condition", "arguments", "whole", "partial"),
    [
        pytest.param(
            _LOKI,
            _WANTS_FATAL,
            {"limit": 2},
            lambda *_: httpx.Response(200, json=_streams("a")),
            lambda *_: httpx.Response(200, json=_streams("a", "b")),
            id="loki-limit-reached",
        ),
        pytest.param(
            _LOKI,
            _WANTS_FATAL,
            {},
            lambda *_: httpx.Response(200, json=_streams("a")),
            lambda *_: httpx.Response(200, json=_streams("a" * _LOKI_LINE_CHARS + "fatal")),
            id="loki-line-cut",
        ),
        pytest.param(
            _LOKI,
            "non_empty",
            {},
            lambda *_: httpx.Response(200, json=_streams()),
            lambda *_: httpx.Response(200, json={**_streams(), "warnings": ["partial data"]}),
            id="loki-warned",
        ),
        pytest.param(
            _SEARCH,
            _WANTS_DONE,
            {},
            _jira({"issues": [_issue()], "isLast": True}),
            _jira({"issues": [_issue()], "nextPageToken": "t2"}),
            id="jira-more-pages",
        ),
        pytest.param(
            _SEARCH,
            {"path": "$[*].duedate", "in": ["2027-01-01"]},
            {"fields": ["duedate"]},
            _jira({"issues": [_issue(duedate=None)]}),
            _jira({"issues": [_issue()]}),
            id="jira-field-left-out",
        ),
        pytest.param(
            _NOTION,
            _WANTS_DONE_ROW,
            {"count": 1},
            _notion({"results": [_row()], "has_more": False}),
            _notion({"results": [_row()], "has_more": True, "next_cursor": "c2"}),
            id="notion-more-rows",
        ),
        pytest.param(
            _NOTION,
            "non_empty",
            {},
            _notion({"results": [], "has_more": False}),
            _notion({"results": [], "has_more": False, "request_status": {"type": "incomplete"}}),
            id="notion-query-stopped",
        ),
        pytest.param(
            _NOTION,
            _WANTS_DONE_ROW,
            {},
            _notion({"results": [_row()], "has_more": False}),
            _notion({"results": [_row(has_more=True)], "has_more": False}),
            id="notion-property-cut",
        ),
    ],
)
async def test_what_a_partial_read_left_out_never_skips(monkeypatch, tool, condition, arguments, whole, partial):
    _serve(monkeypatch, whole)
    assert not (await _check(tool, condition, **arguments)).passed

    _serve(monkeypatch, partial)
    outcome = await _check(tool, condition, **arguments)
    assert outcome.passed
    assert "partial" in (outcome.error or "")


@pytest.mark.parametrize(
    ("data", "condition", "settled"),
    [
        ([], "non_empty", False),
        ([{"s": "a"}], "empty", True),
        (3, "empty", False),
        ([{"s": "a"}], {"path": "$[*].s", "in": ["b"]}, False),
        ([{"s": "a"}], {"path": "$[*].s", "contains": "b"}, False),
        ([{"s": "a"}], {"path": "$[*].s", "none_in": ["a"]}, True),
        ([{"s": "a"}], {"path": "$[*].s", "not_in": ["a"]}, True),
        ([{}], {"path": "$[*].s", "not_in": ["a"]}, False),
    ],
)
def test_the_part_read_settles_a_condition_only_when_the_rest_cannot_change_it(data, condition, settled):
    assert settled_by_part(data, condition) is settled


# --- The records ------------------------------------------------------------


def test_loki_metric_samples_are_records():
    vector = {"resultType": "vector", "result": [{"metric": {"ns": "a"}, "value": [1766912400, "3"]}]}
    matrix = {"resultType": "matrix", "result": [{"metric": {"ns": "a"}, "values": [[1766912400, "3"]]}]}
    expected = [{"labels": {"ns": "a"}, "timestamp": "2025-12-28T09:00:00+00:00", "value": "3"}]
    for data in (vector, matrix):
        # The line limit does not bound a metric query.
        assert _loki_records({"status": "success", "data": data}, 1) == (expected, False)


def test_loki_records_are_bounded_and_say_so():
    line = "x" * _LOKI_LINE_CHARS
    records, partial = _loki_records(_streams(*[line] * 900), 1000)
    assert partial
    assert records
    assert sum(len(r["line"]) for r in records) <= _LOKI_RECORDS_CHARS


async def test_jira_records_carry_the_requested_fields(monkeypatch):
    issue = _issue(
        assignee={"displayName": "Ann"},
        duedate=None,
        labels=["a", "b"],
        parent={"key": "DEMO-9", "fields": {"summary": "Epic"}},
        customfield_1={"value": "High"},
    )
    _serve(monkeypatch, _jira({"issues": [issue]}))
    result = await _call(_SEARCH, fields="summary,status,assignee,duedate,labels,parent,customfield_1")
    assert not result.partial
    assert result.structured == [
        {
            "key": "DEMO-1",
            "id": "10",
            "summary": "Broken",
            "status": "Open",
            "assignee": "Ann",
            "duedate": None,
            "labels": ["a", "b"],
            "parent": "DEMO-9",
            "customfield_1": "High",
        }
    ]


async def test_a_flow_node_keeps_its_text_and_gains_the_items(monkeypatch):
    _serve(monkeypatch, _notion({"results": [_row()], "has_more": False}))
    result = await _call(_NOTION)
    assert "ID: p1" in result.content
    items = operation_data(result)["items"]
    assert [item["id"] for item in items] == ["p1"]
    json.dumps(items)

    _serve(monkeypatch, _jira({}, 3))
    assert operation_data(await _call(_COUNT)) == {}
