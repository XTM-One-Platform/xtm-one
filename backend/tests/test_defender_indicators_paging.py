"""list_defender_indicators follows MDE's pages up to ``count``, takes ``$filter``
and ``$orderby``, says when more remain; get_defender_indicator reads one (#5022).
"""

from __future__ import annotations

from typing import Any
from urllib.parse import parse_qsl, urlsplit

import pytest

from app.integrations.providers import defender as df
from app.tools.base import CallableToolExecutor, ToolCall

_URL = "https://api.securitycenter.microsoft.com/api/indicators"


class _Resp:
    def __init__(self, payload: dict[str, Any], status_code: int = 200):
        self._payload = payload
        self.status_code = status_code

    def json(self) -> dict[str, Any]:
        return self._payload


def _indicator(n: int) -> dict[str, Any]:
    return {
        "id": str(22000 + n),
        "indicatorValue": f"host{n}.example.com",
        "indicatorType": "DomainName",
        "action": "Block",
        "severity": "High",
        "title": f"IOC {n}",
        "createdBy": "agent",
        "expirationTime": "2027-01-01T00:00:00Z",
    }


def _pages(total: int, size: int = 100) -> list[dict[str, Any]]:
    items = [_indicator(n) for n in range(total)]
    pages = []
    for start in range(0, total, size):
        page: dict[str, Any] = {"value": items[start : start + size]}
        if start + size < total:
            page["@odata.nextLink"] = f"{_URL}?$top=100&$skiptoken=p{start + size}"
        pages.append(page)
    return pages


class _Mde:
    """Answers each GET with the next scripted (payload | (status, error)) entry and records the call."""

    def __init__(self, answers: list[Any]):
        self.answers = list(answers)
        self.calls: list[dict[str, Any]] = []

    async def __call__(self, _client, method, url, provider, op, **kwargs):
        self.calls.append({"method": method, "url": url, **kwargs})
        answer = self.answers.pop(0)
        if isinstance(answer, tuple):
            status, err = answer
            return _Resp({}, status), err
        return _Resp(answer), None


async def _run(monkeypatch, mde: _Mde, name: str, **arguments: Any):
    async def _token(*_a, **_k):
        return "dummy-token"

    monkeypatch.setattr(df, "safe_request", mde)
    monkeypatch.setattr(df, "_get_token", _token)
    executor = CallableToolExecutor()
    df.build_tools(token="tenant||client||secret", executor=executor)
    return await executor.execute_tool(ToolCall(id="call-1", name=name, arguments=arguments))


@pytest.mark.asyncio
async def test_count_200_follows_pages_and_says_more_remain(monkeypatch):
    mde = _Mde(_pages(250))
    result = await _run(monkeypatch, mde, "list_defender_indicators", count=200)

    assert not result.is_error
    assert len(mde.calls) == 2
    assert mde.calls[0]["url"] == _URL
    assert mde.calls[0]["params"] == {"$top": 100}
    assert mde.calls[1]["url"] == f"{_URL}?$top=100&$skiptoken=p100"
    assert "params" not in mde.calls[1]
    assert result.content.count("→ action:") == 200
    assert "host199.example.com" in result.content
    assert "More indicators remain past count=200" in result.content
    assert f"page_token={_URL}?$top=100&$skiptoken=p200" in result.content


@pytest.mark.asyncio
async def test_count_1000_reads_every_page_and_says_nothing_remains(monkeypatch):
    mde = _Mde(_pages(250))
    result = await _run(monkeypatch, mde, "list_defender_indicators", count=1000)

    assert not result.is_error
    assert len(mde.calls) == 3
    assert result.content.count("→ action:") == 250
    assert "More indicators remain" not in result.content


@pytest.mark.asyncio
async def test_count_is_capped_at_1000(monkeypatch):
    mde = _Mde(_pages(250))
    await _run(monkeypatch, mde, "list_defender_indicators", count=5000)
    assert mde.calls[0]["params"]["$top"] == 100


@pytest.mark.asyncio
async def test_odata_filter_is_sent_as_filter(monkeypatch):
    match = _indicator(7) | {"indicatorValue": "example.com"}
    mde = _Mde([{"value": [match]}])
    result = await _run(monkeypatch, mde, "list_defender_indicators", odata_filter="indicatorValue eq 'example.com'")

    assert not result.is_error
    assert mde.calls[0]["params"]["$filter"] == "indicatorValue eq 'example.com'"
    assert "example.com" in result.content
    assert result.content.count("→ action:") == 1
    assert "More indicators remain" not in result.content


@pytest.mark.asyncio
async def test_orderby_is_sent(monkeypatch):
    mde = _Mde([{"value": [_indicator(1)]}])
    await _run(monkeypatch, mde, "list_defender_indicators", orderby="creationTimeDateTimeUtc desc")
    assert mde.calls[0]["params"]["$orderby"] == "creationTimeDateTimeUtc desc"


@pytest.mark.asyncio
async def test_a_cut_page_answers_a_skip_token_that_resumes(monkeypatch):
    mde = _Mde([{"value": [_indicator(n) for n in range(30)]}])
    result = await _run(monkeypatch, mde, "list_defender_indicators", count=20, orderby="id desc")
    assert result.content.count("→ action:") == 20
    token = result.content.split("page_token=")[1].split(" ")[0]
    query = dict(parse_qsl(urlsplit(token).query))
    assert query["$skip"] == "20"
    assert query["$orderby"] == "id desc"

    mde2 = _Mde([{"value": [_indicator(n) for n in range(20, 30)]}])
    resumed = await _run(monkeypatch, mde2, "list_defender_indicators", page_token=token)
    assert mde2.calls[0]["url"] == token
    assert resumed.content.count("→ action:") == 10


@pytest.mark.asyncio
async def test_a_foreign_page_token_is_refused(monkeypatch):
    mde = _Mde([])
    result = await _run(
        monkeypatch, mde, "list_defender_indicators", page_token="https://evil.example/api/indicators?x=1"
    )
    assert "page_token must be" in result.content
    assert mde.calls == []


@pytest.mark.asyncio
async def test_default_call_keeps_its_output_format(monkeypatch):
    items = [_indicator(n) for n in range(3)]
    mde = _Mde([{"value": items}])
    result = await _run(monkeypatch, mde, "list_defender_indicators")

    assert mde.calls[0]["params"] == {"$top": 50}
    expected = df.format_entity_list(items, df._format_indicator, noun="indicator")
    assert result.content == expected
    assert "[DomainName] host0.example.com → action: Block (severity: High)" in result.content


@pytest.mark.asyncio
async def test_get_defender_indicator_reads_one(monkeypatch):
    ind = _indicator(5) | {"creationTimeDateTimeUtc": "2026-12-10T08:00:00Z", "generateAlert": True}
    mde = _Mde([ind])
    result = await _run(monkeypatch, mde, "get_defender_indicator", indicator_id="22005")

    assert not result.is_error
    assert mde.calls[0]["url"] == f"{_URL}/22005"
    assert mde.calls[0]["expected_statuses"] == {404}
    assert "Indicator 22005: [DomainName] host5.example.com" in result.content
    assert "Action: Block" in result.content
    assert "Expires:" in result.content


@pytest.mark.asyncio
async def test_get_defender_indicator_not_found_is_clean(monkeypatch):
    mde = _Mde([(404, "Error: Microsoft Defender resource not found")])
    result = await _run(monkeypatch, mde, "get_defender_indicator", indicator_id="99999")
    assert result.content.startswith("No indicator with id 99999")
