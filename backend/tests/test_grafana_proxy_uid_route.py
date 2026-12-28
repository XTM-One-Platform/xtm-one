"""Grafana datasource proxy by uid, and labelled series in run_grafana_query (#3260).

Grafana 13 answers 404 on the numeric-id proxy route
``/api/datasources/proxy/{id}/...`` (deprecated since Grafana 9): every Loki
and Prometheus proxy tool failed with "Grafana resource not found". The tools
now call ``/api/datasources/proxy/uid/{uid}/...`` (uid given, or resolved
from the id once) and fall back to the numeric route only on a 404.

``run_grafana_query`` rendered the first frame only, without its labels, so a
``sum by (namespace)`` answer showed one unlabelled series.
"""

from __future__ import annotations

import httpx
import pytest

from app.api.v1.integration_catalog import build_dummy_token
from app.integrations.providers.grafana import _format_table, build_tools
from app.tools.base import CallableToolExecutor, ToolResult

_UID = "P8E80F9AEF21F6940"

_PROXY_TOOLS = [
    ("query_loki_logs", {"datasource_id": 5, "expr": '{namespace="kgateway-system"}', "limit": 3}, "hello"),
    ("get_loki_labels", {"datasource_id": 5}, "namespace"),
    ("get_loki_label_values", {"datasource_id": 5, "label": "namespace"}, "kgateway-system"),
    ("get_loki_series", {"datasource_id": 5}, 'namespace="kgateway-system"'),
    ("get_loki_log_stats", {"datasource_id": 5, "query": '{namespace="x"}'}, "Streams"),
    ("get_prometheus_metric_names", {"datasource_id": 5}, "up"),
    ("get_prometheus_label_values", {"datasource_id": 5, "label": "job"}, "up"),
]


def _upstream_body(path: str) -> dict:
    if path.endswith("/query_range"):
        return {
            "status": "success",
            "data": {
                "resultType": "streams",
                "result": [
                    {
                        "stream": {"namespace": "kgateway-system"},
                        "values": [["1700000000000000000", "hello"]],
                    }
                ],
            },
        }
    if path.endswith("/series"):
        return {"status": "success", "data": [{"namespace": "kgateway-system"}]}
    if path.endswith("/index/stats"):
        return {"streams": 2, "entries": 10, "chunks": 1, "bytes": 2048}
    if path.endswith("/loki/api/v1/labels"):
        return {"status": "success", "data": ["namespace"]}
    if "/loki/api/v1/label/" in path:
        return {"status": "success", "data": ["kgateway-system"]}
    return {"status": "success", "data": ["up"]}


def _grafana_13(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """A Grafana 13 stand-in: 404 on the numeric proxy route, 200 by uid."""
    paths: list[str] = []

    async def fake_request(self, method, url, **kwargs):
        path = httpx.URL(url).path
        paths.append(path)
        if path == "/api/datasources":
            return httpx.Response(200, json=[{"id": 5, "uid": _UID, "type": "loki", "name": "Loki-prod"}])
        if path.startswith(f"/api/datasources/proxy/uid/{_UID}/"):
            return httpx.Response(200, json=_upstream_body(path))
        return httpx.Response(404, json={"message": "Not found"})

    monkeypatch.setattr(httpx.AsyncClient, "request", fake_request)
    return paths


def _tools() -> CallableToolExecutor:
    executor = CallableToolExecutor()
    build_tools(token=build_dummy_token("grafana"), executor=executor)
    return executor


@pytest.mark.asyncio
@pytest.mark.parametrize(("tool_name", "kwargs", "expected"), _PROXY_TOOLS)
async def test_proxy_tools_answer_by_uid_when_the_numeric_route_is_gone(monkeypatch, tool_name, kwargs, expected):
    paths = _grafana_13(monkeypatch)

    answer = await _tools()._handlers[tool_name](**kwargs)
    result = answer.content if isinstance(answer, ToolResult) else answer

    assert "not found" not in result.lower(), result
    assert expected in result
    assert not any(p.startswith("/api/datasources/proxy/5/") for p in paths)


@pytest.mark.asyncio
async def test_uid_given_skips_the_resolution(monkeypatch):
    paths = _grafana_13(monkeypatch)

    result = await _tools()._handlers["get_loki_labels"](datasource_uid=_UID)

    assert "namespace" in result
    assert paths == [f"/api/datasources/proxy/uid/{_UID}/loki/api/v1/labels"]


@pytest.mark.asyncio
async def test_uid_is_resolved_once_per_toolset(monkeypatch):
    paths = _grafana_13(monkeypatch)
    executor = _tools()

    await executor._handlers["get_loki_labels"](datasource_id=5)
    await executor._handlers["get_loki_labels"](datasource_id=5)

    assert paths.count("/api/datasources") == 1


@pytest.mark.asyncio
async def test_numeric_route_is_the_fallback_on_an_old_grafana(monkeypatch):
    paths: list[str] = []

    async def fake_request(self, method, url, **kwargs):
        path = httpx.URL(url).path
        paths.append(path)
        if path == "/api/datasources":
            return httpx.Response(200, json=[{"id": 5, "uid": _UID, "type": "loki"}])
        if path.startswith("/api/datasources/proxy/5/"):
            return httpx.Response(200, json={"status": "success", "data": ["job"]})
        return httpx.Response(404, json={"message": "Not found"})

    monkeypatch.setattr(httpx.AsyncClient, "request", fake_request)

    result = await _tools()._handlers["get_loki_labels"](datasource_id=5)

    assert "job" in result
    assert paths[-2:] == [
        f"/api/datasources/proxy/uid/{_UID}/loki/api/v1/labels",
        "/api/datasources/proxy/5/loki/api/v1/labels",
    ]


@pytest.mark.asyncio
async def test_a_404_on_every_route_names_the_routes(monkeypatch):
    async def fake_request(self, method, url, **kwargs):
        if httpx.URL(url).path == "/api/datasources":
            return httpx.Response(200, json=[{"id": 5, "uid": _UID}])
        return httpx.Response(404, json={"message": "Not found"})

    monkeypatch.setattr(httpx.AsyncClient, "request", fake_request)

    result = await _tools()._handlers["get_prometheus_metric_names"](datasource_id=5)

    assert "resource not found" in result
    assert f"/api/datasources/proxy/uid/{_UID}/api/v1/label/__name__/values" in result
    assert "/api/datasources/proxy/5/api/v1/label/__name__/values" in result


@pytest.mark.asyncio
async def test_no_datasource_identifier_is_refused_before_any_call(monkeypatch):
    calls: list[str] = []

    async def fake_request(self, method, url, **kwargs):
        calls.append(url)
        return httpx.Response(200, json={})

    monkeypatch.setattr(httpx.AsyncClient, "request", fake_request)

    result = await _tools()._handlers["query_loki_logs"](expr='{job="x"}')

    assert "datasource identifier is required" in result
    assert calls == []


def test_schemas_accept_the_uid_and_no_longer_require_the_id():
    definitions = build_tools(token=build_dummy_token("grafana"), executor=CallableToolExecutor())
    by_name = {d.name: d for d in definitions}
    for name, _, _ in _PROXY_TOOLS:
        schema = by_name[name].input_schema
        assert "datasource_uid" in schema["properties"], name
        assert "datasource_id" not in schema.get("required", []), name


def _frame(namespace: str, values: list[list]) -> dict:
    return {
        "schema": {
            "fields": [
                {"name": "Time", "type": "time"},
                {"name": "Value", "type": "number", "labels": {"namespace": namespace}},
            ]
        },
        "data": {"values": values},
    }


def test_every_frame_is_rendered_with_its_series_labels():
    data = {
        "results": {
            "A": {
                "frames": [
                    _frame("a", [[1, 2], [10, 11]]),
                    _frame("b", [[1, 2], [20, 21]]),
                ]
            }
        }
    }

    result = _format_table(data)

    assert '[A] {namespace="a"} Results (2 rows):' in result
    assert '[A] {namespace="b"} Results (2 rows):' in result
    assert "1 | 10" in result and "2 | 21" in result


@pytest.mark.asyncio
async def test_run_grafana_query_shows_two_labelled_series(monkeypatch):
    body = {"results": {"A": {"frames": [_frame("a", [[1], [3]]), _frame("b", [[1], [4]])]}}}

    async def fake_request(self, method, url, **kwargs):
        return httpx.Response(200, json=body)

    monkeypatch.setattr(httpx.AsyncClient, "request", fake_request)

    result = await _tools()._handlers["run_grafana_query"](
        expr='sum by (namespace) (count_over_time({namespace=~"a|b"}[5m]))', datasource_uid=_UID
    )

    assert '{namespace="a"}' in result and '{namespace="b"}' in result
    assert "1 | 3" in result and "1 | 4" in result


def test_total_row_cap_counts_the_series_left_out():
    frames = [_frame(str(i), [[1, 2, 3], [i, i, i]]) for i in range(5)]

    result = _format_table({"results": {"A": {"frames": frames}}}, max_rows=10, max_total_rows=6)

    assert result.count("Results (3 rows):") == 2
    assert "3 more series left out past 6 rows" in result


def test_single_unlabelled_frame_keeps_the_old_shape():
    data = {
        "results": {
            "A": {
                "frames": [
                    {
                        "schema": {"fields": [{"name": "Time"}, {"name": "Value"}]},
                        "data": {"values": [[1], [5]]},
                    }
                ]
            }
        }
    }

    result = _format_table(data)

    assert result.splitlines()[0] == "[A] Results (1 rows):"
    assert "Time | Value" in result
