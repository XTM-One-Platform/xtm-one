"""query_loki_logs names the upstream cause of a server error.

A 502/503/504 from the Grafana datasource proxy used to read "temporarily
unavailable" whatever the cause, so a heavy query hitting the gateway
timeout could not be told from an outage. These tests pin the answer:
status, elapsed time, the upstream's words and a verdict. A slow attempt is a
heavy query whatever the body says, and is sent once (#382).
"""

from __future__ import annotations

import httpx
import pytest

from app.api.v1.integration_catalog import build_dummy_token
from app.integrations import http as http_mod
from app.integrations.http import RequestAttempts
from app.integrations.providers.grafana import _loki_server_error, build_tools
from app.tools.base import CallableToolExecutor


class _Clock:
    """A monotonic clock the fake requests and waits move forward."""

    def __init__(self) -> None:
        self.now = 1000.0

    def monotonic(self) -> float:
        return self.now

    @staticmethod
    def time() -> float:
        return 1_700_000_000.0


def _query_loki(
    monkeypatch: pytest.MonkeyPatch,
    responses: list[httpx.Response],
    *,
    attempt_seconds: list[float] | None = None,
    wait_seconds: float = 0.0,
):
    """The tool over *responses*, each taking its ``attempt_seconds`` (the last
    of either list repeats) and each wait between attempts ``wait_seconds``."""
    calls = {"n": 0}
    clock = _Clock()
    durations = attempt_seconds or [0.1]

    async def fake_request(self, method, url, **kwargs):
        calls["n"] += 1
        clock.now += durations[min(calls["n"], len(durations)) - 1]
        return responses[min(calls["n"], len(responses)) - 1]

    async def fake_sleep(_secs):
        clock.now += wait_seconds

    monkeypatch.setattr(http_mod, "time", clock)
    monkeypatch.setattr("app.integrations.providers.grafana.time", clock)
    monkeypatch.setattr(httpx.AsyncClient, "request", fake_request)
    monkeypatch.setattr("app.integrations.http.asyncio.sleep", fake_sleep)
    executor = CallableToolExecutor()
    build_tools(token=build_dummy_token("grafana"), executor=executor)
    return executor._handlers["query_loki_logs"], calls


@pytest.mark.asyncio
async def test_gateway_timeout_names_the_cause_and_the_elapsed_time(monkeypatch):
    fn, calls = _query_loki(
        monkeypatch,
        [httpx.Response(504, text="<html><body><h1>504 Gateway Time-out</h1></body></html>")],
    )

    result = await fn(datasource_uid="loki-uid", expr='{job="x"} |~ "err.*"')

    assert calls["n"] == 4  # the transient retries still run first
    assert "HTTP 504 after" in result
    assert " ms (retries included)." in result
    assert "Upstream said: 504 Gateway Time-out" in result
    assert "<html>" not in result
    assert "Verdict: gateway timeout" in result
    assert "narrow the time range" in result
    assert "temporarily unavailable" not in result


@pytest.mark.asyncio
async def test_502_with_a_timeout_body_is_a_gateway_timeout(monkeypatch):
    fn, _ = _query_loki(
        monkeypatch,
        [httpx.Response(502, json={"message": "context deadline exceeded"})],
    )

    result = await fn(datasource_uid="loki-uid", expr='{job="x"}')

    assert "HTTP 502 after" in result
    assert "deadline exceeded" in result
    assert "Verdict: gateway timeout" in result


@pytest.mark.asyncio
async def test_502_without_a_timeout_reads_as_unavailable(monkeypatch):
    fn, _ = _query_loki(monkeypatch, [httpx.Response(502, text="Bad Gateway")])

    result = await fn(datasource_uid="loki-uid", expr='{job="x"}')

    assert "Upstream said: Bad Gateway" in result
    assert "Verdict: upstream unavailable" in result
    assert "check_datasource_health" in result


@pytest.mark.asyncio
async def test_transient_502_then_success_answers_the_logs(monkeypatch):
    body = {
        "status": "success",
        "data": {
            "resultType": "streams",
            "result": [{"stream": {"job": "x"}, "values": [["1700000000000000000", "hello"]]}],
        },
    }
    fn, calls = _query_loki(monkeypatch, [httpx.Response(502, text="Bad Gateway"), httpx.Response(200, json=body)])

    result = (await fn(datasource_uid="loki-uid", expr='{job="x"}')).content

    assert calls["n"] == 2
    assert "hello" in result
    assert "Verdict" not in result


@pytest.mark.asyncio
async def test_slow_502_is_sent_once_and_reads_as_a_heavy_query(monkeypatch):
    fn, calls = _query_loki(monkeypatch, [httpx.Response(502, text="404 page not found")], attempt_seconds=[31.0])

    result = await fn(datasource_uid="loki-uid", expr='{cluster="x"} |~ "(?i)err"')

    assert calls["n"] == 1
    assert "HTTP 502 after 31000 ms" in result
    assert "Attempts: 1, the last one 31000 ms." in result
    assert "Upstream said: 404 page not found" in result
    assert "Verdict: slow query. The query is too heavy" in result
    assert "narrow the time range" in result
    assert "unavailable" not in result
    assert "Retry later" not in result


@pytest.mark.asyncio
async def test_a_slow_attempt_after_a_fast_one_stops_the_retries(monkeypatch):
    fn, calls = _query_loki(monkeypatch, [httpx.Response(502, text="Bad Gateway")], attempt_seconds=[0.1, 20.0])

    result = await fn(datasource_uid="loki-uid", expr='{job="x"}')

    assert calls["n"] == 2
    assert "Attempts: 2, the last one 20000 ms." in result
    assert "Verdict: slow query" in result


@pytest.mark.asyncio
async def test_fast_failures_past_the_threshold_in_total_read_as_unavailable(monkeypatch):
    fn, calls = _query_loki(
        monkeypatch,
        [httpx.Response(502, text="Bad Gateway")],
        attempt_seconds=[6.0],
        wait_seconds=4.0,
    )

    result = await fn(datasource_uid="loki-uid", expr='{job="x"}')

    assert calls["n"] == 4
    assert "HTTP 502 after 36000 ms" in result
    assert "Attempts: 4, the last one 6000 ms." in result
    assert "Verdict: upstream unavailable" in result
    assert "narrow the time range" not in result


def test_client_errors_pass_through_unchanged():
    resp = httpx.Response(400, json={"message": "parse error"})
    slow = RequestAttempts(count=1, last_seconds=30.0)
    assert _loki_server_error("Error: bad", resp, 12, slow) == "Error: bad"
    assert _loki_server_error("Error: net", None, 12, slow) == "Error: net"


def test_upstream_detail_is_bounded():
    resp = httpx.Response(503, text="x" * 5000)
    result = _loki_server_error("Error: down", resp, 3, RequestAttempts(count=1))
    detail = result.split("Upstream said: ", 1)[1].split("\n", 1)[0]
    assert len(detail) == 300
