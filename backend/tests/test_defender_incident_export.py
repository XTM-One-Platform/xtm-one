"""list_defender_incidents as an audit export (#2949): Graph paging followed up
to ``count``, a creation-date window in ``$filter``, ``output="json"`` with the
Graph objects unmodified, a page token to resume, one retry on a timed-out
page; get_defender_incident shows ``resolvedDateTime``.
"""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Callable
from types import SimpleNamespace
from typing import Any
from urllib.parse import parse_qsl, urlsplit

import pytest

from app.integrations.providers import defender as df
from app.tools.base import CallableToolExecutor, ToolCall, timing_tool_call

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


@pytest.fixture(autouse=True)
def _no_retry_wait(monkeypatch):
    """#5095: the jittered wait before a 500 is tried again is not slept in tests."""
    monkeypatch.setattr(df, "_INCIDENTS_RETRY_DELAY", 0.0)


def _set_clock(monkeypatch, monotonic: Callable[[], float]) -> None:
    """Give the Defender module its own clock.

    ``df.time`` is the ``time`` module every thread of the process reads: its name is
    replaced in the Defender module, never an attribute of the shared module (#7159).
    """
    monkeypatch.setattr(df, "time", SimpleNamespace(monotonic=monotonic))


async def _run(monkeypatch, graph: _Graph, name: str, **arguments: Any):
    monkeypatch.setattr(df, "safe_request", graph)
    return await _run_with_request(monkeypatch, name, **arguments)


async def _run_with_request(monkeypatch, name: str, **arguments: Any):
    """Run *name* with whatever ``safe_request`` stub is installed."""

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
    # count was reached on a page without nextLink: a $skip token lets the caller resume.
    assert dict(parse_qsl(urlsplit(exported["next_page"]).query))["$skip"] == "150"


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
    graph = _Graph([{"value": [_incident(1)]}])

    result = await _run(monkeypatch, graph, "list_defender_incidents")

    # No $orderby: /security/incidents does not support it (#3345).
    assert graph.calls[0]["params"] == {"$top": 25}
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
async def test_plain_call_follows_the_next_link_graph_answers_with_a_short_page(monkeypatch):
    # #3345: Graph applied $filter page by page; page 1 carried one active
    # incident and a nextLink, page 2 the four others.
    graph = _Graph(
        [
            {"value": [_incident(1)], "@odata.nextLink": f"{_URL}?$skiptoken=p1"},
            {"value": [_incident(n) for n in (18, 19, 20, 25)]},
        ]
    )

    result = await _run(monkeypatch, graph, "list_defender_incidents", status="active", count=50)

    assert not result.is_error
    assert len(graph.calls) == 2
    assert graph.calls[0]["params"] == {"$top": 50, "$filter": "status eq 'active'"}
    assert graph.calls[1]["url"] == f"{_URL}?$skiptoken=p1"
    for n in (1, 18, 19, 20, 25):
        assert f"#{n} [high]" in result.content
    # Sorted newest first client-side, as the dropped $orderby asked.
    assert result.content.index("#25 [high]") < result.content.index("#1 [high]")
    assert "More incidents remain" not in result.content


@pytest.mark.asyncio
async def test_plain_call_sends_no_orderby(monkeypatch):
    graph = _Graph([{"value": []}])

    await _run(monkeypatch, graph, "list_defender_incidents", status="active", count=10)

    assert "$orderby" not in graph.calls[0]["params"]


@pytest.mark.asyncio
async def test_plain_call_says_more_remain_when_count_is_reached_before_the_last_page(monkeypatch):
    graph = _Graph(
        [
            {"value": [_incident(1), _incident(2)], "@odata.nextLink": f"{_URL}?$skiptoken=p2"},
            {"value": [_incident(3)], "@odata.nextLink": f"{_URL}?$skiptoken=p3"},
        ]
    )

    result = await _run(monkeypatch, graph, "list_defender_incidents", count=3)

    assert len(graph.calls) == 2
    assert f"More incidents remain: call again with page_token={_URL}?$skiptoken=p3" in result.content


@pytest.mark.asyncio
async def test_plain_call_cut_inside_a_page_says_more_remain(monkeypatch):
    graph = _Graph([{"value": [_incident(n) for n in range(3)]}])

    result = await _run(monkeypatch, graph, "list_defender_incidents", count=2)

    assert "More incidents remain past count=2" in result.content


@pytest.mark.asyncio
async def test_a_timed_out_page_is_tried_once_more(monkeypatch):
    # The empty third answer ends the $skip read past a page without nextLink.
    graph = _Graph([_TIMEOUT, {"value": [_incident(1)]}, {"value": []}])

    result = await _run(monkeypatch, graph, "list_defender_incidents", output="json")

    assert len(graph.calls) == 3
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
    error = "Error: Microsoft Defender server error (500) while trying to list incidents."
    # #5095: the 500 is tried once more before the partial answer.
    graph = _Graph([first, error, error])

    result = await _run(monkeypatch, graph, "list_defender_incidents", count=100)

    # The 50 incidents read are returned, labelled partial, with the failing page to resume from.
    assert "Incident 49" in result.content
    assert "Partial result: the read stopped on an error" in result.content
    assert "server error (500)" in result.content
    assert f"page_token={_URL}?$skiptoken=p50" in result.content
    assert "do not repeat the same call" in result.content


@pytest.mark.asyncio
async def test_a_server_error_after_pages_keeps_the_json_export_partial(monkeypatch):
    """#4770: a 5xx takes the same path as a timeout: what was read, partial, a token and a hint."""
    error = "Error: Microsoft Defender server error (500) while trying to list incidents."
    # #5095: the page is tried twice, then once more without $expand=alerts.
    graph = _Graph([*_skip_pages(100), error, error, error])

    result = await _run(
        monkeypatch, graph, "list_defender_incidents", created_after="2026-06-01", count=1000, output="json"
    )

    assert not result.is_error
    body = json.loads(result.content)
    assert body["count"] == 100
    assert body["partial"] is True
    assert body["error"] == error
    assert _skip_of(body["next_page"]) == "100"
    assert "output='text'" in body["hint"]
    assert len(graph.calls) == 5


def _skip_of(url: str) -> str:
    return dict(parse_qsl(urlsplit(url).query))["$skip"]


def _skip_pages(total: int) -> list[dict[str, Any]]:
    """Pages of 50 that Graph ends without @odata.nextLink, so the export reads on with $skip."""
    return [{"value": [_incident(n) for n in range(start, start + 50)]} for start in range(0, total, 50)]


@pytest.mark.asyncio
@pytest.mark.parametrize("output", ["text", "json"])
async def test_a_page_timing_out_twice_keeps_the_incidents_already_read(monkeypatch, output):
    """#4770: pages 1-8 answer 50 incidents, page 9 times out twice."""
    monkeypatch.setattr(df, "_INCIDENTS_JSON_INLINE_CHARS", 10_000_000)
    graph = _Graph([*_skip_pages(400), _TIMEOUT, _TIMEOUT])

    result = await _run(
        monkeypatch, graph, "list_defender_incidents", created_after="2026-06-01", count=1000, output=output
    )

    assert not result.is_error
    assert len(graph.calls) == 10
    if output == "json":
        body = json.loads(result.content)
        assert body["count"] == 400
        assert [inc["id"] for inc in body["value"]] == [str(n) for n in range(400)]
        assert body["partial"] is True
        assert "timed out" in body["error"]
        assert _skip_of(body["next_page"]) == "400"
    else:
        assert "Incident 0" in result.content
        assert "Incident 399" in result.content
        assert "Partial result: the read stopped on an error" in result.content
        token = result.content.split("page_token=")[1].split()[0]
        assert _skip_of(token) == "400"


@pytest.mark.asyncio
async def test_a_resumed_call_failing_on_its_first_page_answers_the_same_token(monkeypatch):
    """#4770: a call started from a page token whose first page times out twice."""
    token = f"{_URL}?%24top=50&%24filter=createdDateTime+ge+2026-06-01T00%3A00%3A00Z&%24skip=400"
    graph = _Graph([_TIMEOUT, _TIMEOUT])

    result = await _run(monkeypatch, graph, "list_defender_incidents", page_token=token, output="json")

    assert "timed out" in result.content
    assert f"resume with page_token={token}" in result.content
    assert "narrow created_after / created_before or lower count" in result.content
    assert len(graph.calls) == 2


@pytest.mark.asyncio
async def test_a_first_call_failing_on_its_first_page_answers_a_token(monkeypatch):
    graph = _Graph([_TIMEOUT, _TIMEOUT])

    result = await _run(monkeypatch, graph, "list_defender_incidents", created_after="2026-06-01", output="json")

    assert "timed out" in result.content
    token = result.content.split("page_token=")[1].split()[0]
    assert token.startswith(f"{_URL}?")
    assert _skip_of(token) == "0"
    assert "createdDateTime ge 2026-06-01T00:00:00Z" in dict(parse_qsl(urlsplit(token).query))["$filter"]


@pytest.mark.asyncio
async def test_the_time_budget_returns_what_was_read_with_a_page_token(monkeypatch):
    """#4770: every page within its own timeout, the call's total budget reached."""
    graph = _SlowGraph(_skip_pages(500), seconds=60)
    _set_clock(monkeypatch, graph.clock)

    result = await _run(
        monkeypatch, graph, "list_defender_incidents", created_after="2026-06-01", count=1000, output="json"
    )

    assert not result.is_error
    body = json.loads(result.content)
    # Started at 0, pages end at 60, 120 and 180 s: the third check is past the 150 s budget.
    assert body["count"] == 150
    assert "partial" not in body
    assert "error" not in body
    assert _skip_of(body["next_page"]) == "150"
    assert len(graph.calls) == 3


class _SlowGraph(_Graph):
    """A _Graph whose every GET takes *seconds* on a fake monotonic clock."""

    def __init__(self, answers: list[dict[str, Any] | str], seconds: float):
        super().__init__(answers)
        self.now = 0.0
        self.seconds = seconds

    def clock(self) -> float:
        return self.now

    async def __call__(self, _client, method, url, provider, op, **kwargs):
        self.now += self.seconds
        return await super().__call__(_client, method, url, provider, op, **kwargs)


class _SharedProcessGraph(_SlowGraph):
    """A _SlowGraph during whose every GET another thread reads the process clock many times."""

    def __init__(self, answers: list[dict[str, Any] | str], seconds: float):
        super().__init__(answers, seconds)
        self.read_elsewhere: list[float] = []

    def _read_the_clock(self) -> None:
        for _ in range(500):
            self.read_elsewhere.append(time.monotonic())

    async def __call__(self, _client, method, url, provider, op, **kwargs):
        reader = threading.Thread(target=self._read_the_clock)
        reader.start()
        reader.join()
        return await super().__call__(_client, method, url, provider, op, **kwargs)


@pytest.mark.asyncio
async def test_another_thread_reading_the_clock_does_not_change_the_time_budget(monkeypatch):
    """#7159: a background thread reads the real clock, and the call still stops on its own."""
    graph = _SharedProcessGraph(_skip_pages(500), seconds=60)
    before = time.monotonic()
    _set_clock(monkeypatch, graph.clock)

    result = await _run(
        monkeypatch, graph, "list_defender_incidents", created_after="2026-06-01", count=1000, output="json"
    )

    body = json.loads(result.content)
    assert body["count"] == 150
    assert _skip_of(body["next_page"]) == "150"
    assert len(graph.calls) == 3
    assert len(graph.read_elsewhere) == 1500
    assert before <= min(graph.read_elsewhere)
    assert max(graph.read_elsewhere) <= time.monotonic()


@pytest.mark.asyncio
@pytest.mark.parametrize("output", ["text", "json"])
async def test_the_call_timeout_stops_before_a_page_that_cannot_finish(monkeypatch, output):
    """#4830: a 30 s call timeout and 12 s pages answer what was read before 30 s, partial, with a token."""
    monkeypatch.setattr(df, "_INCIDENTS_JSON_INLINE_CHARS", 10_000_000)
    graph = _SlowGraph(_skip_pages(500), seconds=12)
    _set_clock(monkeypatch, graph.clock)

    with timing_tool_call(30):
        result = await _run(
            monkeypatch, graph, "list_defender_incidents", created_after="2026-06-01", count=1000, output=output
        )

    assert not result.is_error
    # Budget 20 s: page 1 ends at 12 s, a second 12 s page would end past it.
    assert graph.now < 30
    assert len(graph.calls) == 1
    # The page request's own timeout is capped to the budget left.
    assert graph.calls[0]["timeout"] == 20
    assert graph.calls[0]["max_total_seconds"] == 20
    if output == "json":
        body = json.loads(result.content)
        assert body["count"] == 50
        assert body["partial"] is True
        assert "time limit (30 s)" in body["stopped"]
        assert "do not repeat the same call" in body["hint"]
        assert _skip_of(body["next_page"]) == "50"
    else:
        assert "Incident 49" in result.content
        assert "Partial result: the read stopped before this call's time limit (30 s)." in result.content
        assert "do not repeat the same call" in result.content
        token = result.content.split("page_token=")[1].split()[0]
        assert _skip_of(token) == "50"


@pytest.mark.asyncio
@pytest.mark.parametrize("call_timeout", [None])
async def test_without_a_tighter_call_timeout_the_150_s_budget_is_unchanged(monkeypatch, call_timeout):
    """#4830: no known timeout (outside an agent loop): pages run to 150 s, no per-request cap."""
    monkeypatch.setattr(df, "_INCIDENTS_JSON_INLINE_CHARS", 10_000_000)
    graph = _SlowGraph(_skip_pages(1000), seconds=12)
    _set_clock(monkeypatch, graph.clock)

    with timing_tool_call(call_timeout):
        result = await _run(
            monkeypatch, graph, "list_defender_incidents", created_after="2026-06-01", count=1000, output="json"
        )

    body = json.loads(result.content)
    # 13 pages: the check after the 13th (156 s) is the first past 150 s.
    assert len(graph.calls) == 13
    assert body["count"] == 650
    assert "partial" not in body
    assert _skip_of(body["next_page"]) == "650"
    assert all("timeout" not in call and "max_total_seconds" not in call for call in graph.calls)


@pytest.mark.asyncio
async def test_a_retry_past_the_call_deadline_is_not_made(monkeypatch):
    """#4830: a page timing out at the deadline keeps what was read and is not tried again."""
    monkeypatch.setattr(df, "_INCIDENTS_JSON_INLINE_CHARS", 10_000_000)
    graph = _SlowGraph([*_skip_pages(50), _TIMEOUT, _TIMEOUT], seconds=5)
    _set_clock(monkeypatch, graph.clock)
    real = graph.__call__

    async def _slow_timeout(_client, method, url, provider, op, **kwargs):
        if len(graph.calls) == 1:
            graph.now += 30  # the second page times out at its capped timeout
        return await real(_client, method, url, provider, op, **kwargs)

    monkeypatch.setattr(df, "safe_request", _slow_timeout)

    with timing_tool_call(40):
        result = await _run_with_request(
            monkeypatch, "list_defender_incidents", created_after="2026-06-01", count=1000, output="json"
        )

    body = json.loads(result.content)
    assert len(graph.calls) == 2
    assert body["count"] == 50
    assert body["partial"] is True
    assert _skip_of(body["next_page"]) == "50"


def test_the_budget_follows_the_call_timeout():
    assert df._incidents_budget(None) is None
    assert df._incidents_budget(0) is None
    assert df._incidents_budget(30) == 20
    # A very short call keeps half of it rather than nothing.
    assert df._incidents_budget(12) == 6
    # #5054: a known timeout always bounds the call, the 180 s tool limit included,
    # never past the fixed 150 s budget, with up to 25 s kept for the answer and an ingest.
    assert df._incidents_budget(160) == 135
    assert df._incidents_budget(180) == 150
    assert df._incidents_budget(300) == 150


class _HangingGraph(_SlowGraph):
    """12 s pages; from page *hang_from* on, a GET hangs until its own timeout, then times out."""

    def __init__(self, answers: list[dict[str, Any] | str], hang_from: int):
        super().__init__(answers, seconds=12)
        self.hang_from = hang_from
        self.ends: list[float] = []

    async def __call__(self, _client, method, url, provider, op, **kwargs):
        self.calls.append({"method": method, "url": url, **kwargs})
        # No request may be sent with a timeout reaching past the deadline.
        self.ends.append(self.now + float(kwargs.get("timeout", 10_000)))
        if len(self.calls) >= self.hang_from:
            self.now += float(kwargs.get("timeout", df._INCIDENTS_TIMEOUT))
            return None, _TIMEOUT
        self.now += self.seconds
        return _Resp(self.answers.pop(0)), None


@pytest.mark.asyncio
@pytest.mark.parametrize("output", ["text", "json"])
async def test_at_the_180_s_tool_limit_a_late_timeout_answers_the_partial_read(monkeypatch, output):
    """#5054: at the default 180 s limit, a page timing out near the end returns what was read, with a token."""
    monkeypatch.setattr(df, "_INCIDENTS_JSON_INLINE_CHARS", 10_000_000)
    graph = _HangingGraph(_skip_pages(1000), hang_from=12)
    _set_clock(monkeypatch, graph.clock)

    with timing_tool_call(180):
        result = await _run(
            monkeypatch, graph, "list_defender_incidents", created_after="2026-06-01", count=1000, output=output
        )

    assert not result.is_error
    # 11 pages of 12 s (132 s), then page 12 hangs until the 150 s deadline: no retry past it.
    assert graph.now <= 150 < 180
    assert len(graph.calls) == 12
    assert all("timeout" in call and "max_total_seconds" in call for call in graph.calls)
    assert max(graph.ends) <= 150
    if output == "json":
        body = json.loads(result.content)
        assert body["count"] == 550
        assert body["partial"] is True
        assert "timed out" in body["error"]
        assert _skip_of(body["next_page"]) == "550"
    else:
        assert "Incident 549" in result.content
        token = result.content.split("page_token=")[1].split()[0]
        assert _skip_of(token) == "550"


@pytest.mark.asyncio
async def test_at_the_180_s_tool_limit_the_slowest_page_guard_stops_before_the_deadline(monkeypatch):
    """#5054: steady 12 s pages at 180 s stop before a page that would end past the 150 s deadline."""
    monkeypatch.setattr(df, "_INCIDENTS_JSON_INLINE_CHARS", 10_000_000)
    graph = _SlowGraph(_skip_pages(1000), seconds=12)
    _set_clock(monkeypatch, graph.clock)

    with timing_tool_call(180):
        result = await _run(
            monkeypatch, graph, "list_defender_incidents", created_after="2026-06-01", count=1000, output="json"
        )

    body = json.loads(result.content)
    # Page 12 ends at 144 s: 6 s left is less than the slowest page, page 13 is not started.
    assert len(graph.calls) == 12
    assert graph.now == 144
    assert body["count"] == 600
    assert body["partial"] is True
    assert "time limit (180 s)" in body["stopped"]
    assert _skip_of(body["next_page"]) == "600"
    assert all(call["timeout"] <= 60 and call["max_total_seconds"] <= 150 for call in graph.calls)


@pytest.mark.asyncio
async def test_at_the_180_s_tool_limit_to_workset_ingests_the_partial_read_and_its_token(monkeypatch):
    """#5054: through to_workset the partial read is ingested and the receipt carries the resume token."""
    from app.services.workset_split import SplitSpec, split_result
    from app.tools.base import WORKSET_INGEST_ARGUMENT, CompositeToolExecutor, ToolDefinition, ToolResult

    monkeypatch.setattr(df, "_INCIDENTS_JSON_INLINE_CHARS", 10_000_000)
    # Pages 1-7 end at 84 s, page 8 hangs to the deadline (one call ingests 500 items at most).
    graph = _HangingGraph(_skip_pages(500), hang_from=8)
    _set_clock(monkeypatch, graph.clock)
    monkeypatch.setattr(df, "safe_request", graph)

    async def _token(*_a, **_k):
        return "dummy-token"

    monkeypatch.setattr(df, "_get_token", _token)
    defender = CallableToolExecutor()
    definitions = df.build_tools(token="tenant||client||secret", executor=defender)

    ingested: list[Any] = []

    class _Ingestor:
        async def ingest(self, *, call, result, spec, personal_records=False):
            split = split_result(result.content, SplitSpec.from_argument(spec), result.structured)
            ingested.append(split)
            return ToolResult(tool_call_id=result.tool_call_id, content=f"RECEIPT {split.preamble}")

    class _Workset(CallableToolExecutor):
        def on_composite(self, composite) -> None:
            composite.workset_ingestor = _Ingestor()

    composite = CompositeToolExecutor()
    composite.add_tools(list(definitions), defender)
    composite.add_tools(
        [ToolDefinition(name="workset_list_items", description="t", input_schema={"type": "object"}, source="t")],
        _Workset(),
    )

    with timing_tool_call(180):
        result = await composite.execute_tool(
            ToolCall(
                id="call-1",
                name="list_defender_incidents",
                arguments={
                    "created_after": "2026-06-01",
                    "count": 500,
                    "output": "json",
                    WORKSET_INGEST_ARGUMENT: {"json_path": "value", "ref_field": "id"},
                },
            )
        )

    assert graph.now <= 150
    assert len(ingested) == 1
    assert max(graph.ends) <= 150
    assert len(ingested[0].items) == 350
    assert result.content.startswith("RECEIPT ")
    # The values next to the list (what the receipt quotes) carry the partial flag and the token.
    assert "partial: true" in result.content
    token = result.content.split("next_page: ")[1].split(",")[0].strip('"')
    assert _skip_of(token) == "350"


@pytest.mark.asyncio
async def test_window_export_reads_past_a_page_graph_ends_without_next_link(monkeypatch: pytest.MonkeyPatch) -> None:
    """Production retest of 73a0a0d3: a createdDateTime window answered 50, then
    no nextLink, while older in-window incidents remained. The export asks past
    what it read with $skip until a page brings nothing new."""
    older = [_incident(n) for n in range(50, 75)]
    graph = _Graph(
        [
            {"value": [_incident(n) for n in range(50)]},
            {"value": older},
            {"value": []},
        ]
    )

    result = await _run(
        monkeypatch,
        graph,
        "list_defender_incidents",
        count=1000,
        created_after="2026-10-30T06:42:00Z",
        created_before="2026-11-29T06:42:00Z",
        output="json",
    )

    body = json.loads(result.content)
    assert len(graph.calls) == 3
    # The export sends no $orderby: /security/incidents does not support it.
    assert "$orderby" not in graph.calls[0]["params"]
    window = "createdDateTime ge 2026-10-30T06:42:00Z and createdDateTime le 2026-11-29T06:42:00Z"
    for call, skip in ((graph.calls[1], "50"), (graph.calls[2], "75")):
        query = dict(parse_qsl(urlsplit(call["url"]).query))
        assert call["url"].startswith(_URL + "?")
        assert query["$skip"] == skip
        assert query["$filter"] == window
        assert query["$top"] == "50"
    assert body["count"] == 75
    assert body["next_page"] is None


@pytest.mark.asyncio
async def test_window_export_returns_a_skip_token_when_count_is_reached(monkeypatch: pytest.MonkeyPatch) -> None:
    """A page without nextLink that fills count still hands back a $skip token,
    so the caller can tell the window was cut and resume it."""
    graph = _Graph([{"value": [_incident(n) for n in range(50)]}])

    result = await _run(
        monkeypatch,
        graph,
        "list_defender_incidents",
        count=50,
        created_after="2026-10-30T06:42:00Z",
        created_before="2026-11-29T06:42:00Z",
        output="json",
    )

    body = json.loads(result.content)
    assert len(graph.calls) == 1
    assert body["count"] == 50
    query = dict(parse_qsl(urlsplit(body["next_page"]).query))
    assert body["next_page"].startswith(_URL + "?")
    assert query["$skip"] == "50"
    assert query["$filter"] == "createdDateTime ge 2026-10-30T06:42:00Z and createdDateTime le 2026-11-29T06:42:00Z"


@pytest.mark.asyncio
async def test_window_export_follows_three_next_links_under_the_date_filter(monkeypatch: pytest.MonkeyPatch) -> None:
    pages = _pages(130)
    graph = _Graph([*pages, {"value": []}])
    monkeypatch.setattr(df, "_INCIDENTS_JSON_INLINE_CHARS", 10_000_000)

    result = await _run(
        monkeypatch,
        graph,
        "list_defender_incidents",
        count=1000,
        created_after="2026-10-30",
        created_before="2026-11-29",
        output="json",
    )

    body = json.loads(result.content)
    # Page 3 ends without nextLink: one more $skip read comes back empty.
    graph_calls = [c["url"] for c in graph.calls]
    assert graph_calls[1:3] == [f"{_URL}?$skiptoken=p50", f"{_URL}?$skiptoken=p100"]
    assert dict(parse_qsl(urlsplit(graph_calls[3]).query))["$skip"] == "130"
    assert body["count"] == 130
    assert [i["id"] for i in body["value"]] == [str(n) for n in range(130)]


@pytest.mark.asyncio
async def test_a_skip_page_repeating_incidents_ends_the_export(monkeypatch: pytest.MonkeyPatch) -> None:
    first = [_incident(n) for n in range(50)]
    graph = _Graph([{"value": first}, {"value": first[:10]}])

    result = await _run(
        monkeypatch, graph, "list_defender_incidents", count=100, created_after="2026-10-30", output="json"
    )

    body = json.loads(result.content)
    assert len(graph.calls) == 2
    assert body["count"] == 50
    assert body["next_page"] is None


@pytest.mark.asyncio
async def test_json_export_carries_the_resolution_time_from_the_alerts(monkeypatch: pytest.MonkeyPatch) -> None:
    resolved = _incident(
        11032,
        status="resolved",
        alerts=[
            {"id": "a1", "resolvedDateTime": "2026-11-20T08:30:00Z"},
            {"id": "a2", "resolvedDateTime": "2026-11-21T09:15:00Z"},
        ],
    )
    active = _incident(11033, alerts=[{"id": "a3", "resolvedDateTime": None}])
    graph = _Graph([{"value": [resolved, active]}, {"value": []}])

    result = await _run(monkeypatch, graph, "list_defender_incidents", count=100, output="json")

    body = json.loads(result.content)
    assert graph.calls[0]["params"]["$expand"] == "alerts"
    # The Graph objects stay as received; the resolution time is a derived map.
    assert body["value"][0] == resolved
    assert body["resolved_date_times"] == {"11032": "2026-11-21T09:15:00Z"}


@pytest.mark.asyncio
async def test_get_incident_shows_the_resolution_time_of_its_alerts(monkeypatch: pytest.MonkeyPatch) -> None:
    inc = _incident(
        11032,
        status="resolved",
        lastUpdateDateTime="2026-11-22T09:00:00Z",
        alerts=[{"id": "a1", "title": "A", "resolvedDateTime": "2026-11-21T09:15:00Z"}],
    )
    graph = _Graph([inc])

    result = await _run(monkeypatch, graph, "get_defender_incident", incident_id="11032", include_alerts=False)

    # The alerts are read for the resolution time but not listed.
    assert graph.calls[0]["params"] == {"$expand": "alerts"}
    assert "Resolved: 2026-11-21T09:15:00" in result.content
    assert "Alerts (" not in result.content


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


def _alerts(total: int) -> list[dict[str, Any]]:
    return [{"id": f"al{n}", "title": f"Alert {n}", "severity": "high"} for n in range(1, total + 1)]


@pytest.mark.asyncio
async def test_get_incident_with_more_alerts_than_a_page_names_the_next_offset(monkeypatch):
    """#5100: alerts past the first page are never dropped silently."""
    graph = _Graph([_incident(7, alerts=_alerts(35))])

    result = await _run(monkeypatch, graph, "get_defender_incident", incident_id="7")

    assert "Alerts (35):" in result.content
    assert "(id: al25)" in result.content
    assert "(id: al26)" not in result.content
    assert "Listed alerts 1 to 25 of 35" in result.content
    assert "alert_offset=25" in result.content
    assert "list_defender_alerts with incident_id=7" in result.content


@pytest.mark.asyncio
async def test_get_incident_alert_offset_reads_the_rest(monkeypatch):
    graph = _Graph([_incident(7, alerts=_alerts(35))])

    result = await _run(monkeypatch, graph, "get_defender_incident", incident_id="7", alert_offset=25)

    assert "Alerts (35):" in result.content
    assert "(from alert 26)" in result.content
    assert "(id: al25)" not in result.content
    for n in range(26, 36):
        assert f"(id: al{n})" in result.content
    assert "Listed alerts" not in result.content


@pytest.mark.asyncio
async def test_get_incident_alert_offset_past_the_end_says_so(monkeypatch):
    graph = _Graph([_incident(7, alerts=_alerts(3))])

    result = await _run(monkeypatch, graph, "get_defender_incident", incident_id="7", alert_offset=10)

    assert "alert_offset=10 is past the last alert (3)" in result.content


@pytest.mark.asyncio
async def test_get_incident_with_a_page_of_alerts_or_less_has_no_paging_line(monkeypatch):
    graph = _Graph([_incident(7, alerts=_alerts(25))])

    result = await _run(monkeypatch, graph, "get_defender_incident", incident_id="7")

    assert "(id: al25)" in result.content
    assert "Listed alerts" not in result.content
    assert "past the last alert" not in result.content


def _comments(total: int) -> list[dict[str, Any]]:
    """*total* comments, newest first as Graph answered them: ``note 1`` is the oldest."""
    return [
        {
            "createdDateTime": f"2026-12-{n:02d}T10:00:00.1234567Z",
            "createdByDisplayName": "Ana",
            "comment": f"note {n}.",
        }
        for n in range(total, 0, -1)
    ]


async def _comment_section(monkeypatch: pytest.MonkeyPatch, comments: list[dict[str, Any]], **arguments: Any) -> str:
    """The answer from its Comments header on, alerts not listed."""
    graph = _Graph([_incident(7, comments=comments)])
    result = await _run(monkeypatch, graph, "get_defender_incident", incident_id="7", include_alerts=False, **arguments)
    assert not result.is_error
    content = str(result.content)
    return content[content.index("Comments (") :]


@pytest.mark.asyncio
@pytest.mark.parametrize("newest_first", [True, False])
async def test_get_incident_lists_the_newest_comments_and_names_the_next_offset(
    monkeypatch: pytest.MonkeyPatch, newest_first: bool
) -> None:
    """#6566: the newest comment is listed whatever Graph's order, and the one left out is said."""
    comments = _comments(6) if newest_first else _comments(6)[::-1]

    section = await _comment_section(monkeypatch, comments)

    assert section.splitlines() == [
        "Comments (6), newest first:",
        *(f"  - [2026-12-{n:02d}T10:00:00] Ana: note {n}." for n in (6, 5, 4, 3, 2)),
        "  Listed comments 1 to 5 of 6. For the rest, call get_defender_incident again with comment_offset=5.",
    ]


@pytest.mark.asyncio
async def test_get_incident_comment_offset_reads_the_rest(monkeypatch: pytest.MonkeyPatch) -> None:
    section = await _comment_section(monkeypatch, _comments(6), comment_offset=5)

    assert section.splitlines() == [
        "Comments (6), newest first:",
        "  (from comment 6)",
        "  - [2026-12-01T10:00:00] Ana: note 1.",
    ]


@pytest.mark.asyncio
async def test_get_incident_comment_offset_past_the_end_says_so(monkeypatch: pytest.MonkeyPatch) -> None:
    section = await _comment_section(monkeypatch, _comments(3), comment_offset=10)

    assert "comment_offset=10 is past the last comment (3)" in section
    assert "note" not in section


@pytest.mark.asyncio
async def test_get_incident_with_a_page_of_comments_or_less_has_no_closing_line(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    section = await _comment_section(monkeypatch, _comments(5))

    assert len(section.splitlines()) == 6
    assert "get_defender_incident" not in section


@pytest.mark.asyncio
async def test_get_incident_sorts_comments_on_the_instant_with_undated_ones_last(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """As text, 10:00:00Z sorts after 10:00:00.5Z, and 11:30+02:00 after both."""
    comments = [
        {"comment": "undated"},
        {"createdDateTime": "not a date", "comment": "unreadable"},
        {"createdDateTime": "2026-12-01T11:30:00+02:00", "comment": "first"},
        {"createdDateTime": "2026-12-01T10:00:00Z", "comment": "second"},
        {"createdDateTime": "2026-12-01T10:00:00.5Z", "comment": "third"},
    ]

    section = await _comment_section(monkeypatch, comments)

    listed = [line.rsplit(": ", 1)[1] for line in section.splitlines()[1:]]
    assert listed == ["third", "second", "first", "undated", "unreadable"]


@pytest.mark.asyncio
async def test_get_incident_returns_a_long_comment_whole_on_request(monkeypatch: pytest.MonkeyPatch) -> None:
    comments = _comments(6)
    long_text = "x" * 200 + " the end"
    comments[0]["comment"] = comments[5]["comment"] = long_text

    short = await _comment_section(monkeypatch, comments)
    assert long_text not in short
    assert "cut at 200 characters" in short
    assert "again with full_comments=true." in short

    full = await _comment_section(monkeypatch, comments, full_comments=True)
    assert long_text in full
    assert "cut at" not in full
    # The next call keeps the full text.
    assert "again with comment_offset=5 and full_comments=true." in full

    # On a later page, the call named for the whole text keeps the page.
    rest = await _comment_section(monkeypatch, comments, comment_offset=5)
    assert "again with comment_offset=5 and full_comments=true." in rest


@pytest.mark.asyncio
async def test_get_incident_paging_comments_leaves_the_alerts_unchanged(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _alert_section(**arguments: Any) -> str:
        graph = _Graph([_incident(7, alerts=_alerts(35), comments=_comments(6))])
        result = await _run(monkeypatch, graph, "get_defender_incident", incident_id="7", **arguments)
        content = str(result.content)
        return content[content.index("Alerts (") :]

    default = await _alert_section()
    assert "Listed alerts 1 to 25 of 35" in default
    assert await _alert_section(comment_offset=5, full_comments=True) == default


@pytest.mark.asyncio
async def test_list_alerts_filters_on_incident_id(monkeypatch):
    graph = _Graph([{"value": [{"id": "al1", "title": "A", "incidentId": "7"}]}])

    result = await _run(monkeypatch, graph, "list_defender_alerts", incident_id="7", status="new")

    assert graph.calls[0]["url"].endswith("/security/alerts_v2")
    assert graph.calls[0]["params"]["$filter"] == "status eq 'new' and incidentId eq '7'"
    assert "al1" in result.content
