"""get_defender_recommendation returns the recommendation whose id it was given (#5925).

The single-object endpoint can resolve a vulnerability recommendation id
(``va-_-<vendor>-_-<product>``) to a configuration control of the same
product. The tool compares the returned id with the requested one, resolves a
mismatch through the exact ``id eq`` filter, refuses when that finds none or
several, and prints the id first. The list formatter shows the recommended
version and program.
"""

from __future__ import annotations

from typing import Any

import pytest

from app.integrations.providers import defender as df
from app.integrations.providers.defender import build_tools
from app.tools.base import CallableToolExecutor, ToolCall

_VA_ID = "va-_-acme-_-widget"
_VA = {
    "id": _VA_ID,
    "recommendationName": "Update Acme Widget",
    "productName": "widget",
    "vendor": "acme",
    "recommendedVersion": "4.2.1",
    "recommendedProgram": "Acme Widget 4",
    "severityScore": 0.0,
    "remediationType": "Update",
}
_SCID = {
    "id": "scid-9999",
    "recommendationName": "Turn on widget protection in block mode",
    "productName": "widget",
    "vendor": "acme",
    "severityScore": 9.0,
    "remediationType": "ConfigurationChange",
}


class _StubResponse:
    def __init__(self, payload: dict[str, Any]):
        self._payload = payload

    def json(self) -> dict[str, Any]:
        return self._payload


class _Api:
    def __init__(self, direct: dict[str, Any], filtered: list[dict[str, Any]]):
        self.direct = direct
        self.filtered = filtered
        self.calls: list[dict[str, Any]] = []

    async def __call__(self, _client, method, url, provider, op, **kwargs):
        self.calls.append({"method": method, "url": url, **kwargs})
        if url.endswith("/recommendations"):
            return _StubResponse({"value": self.filtered}), None
        return _StubResponse(self.direct), None


async def _token(*_a, **_k) -> str:
    return "dummy-token"


async def _run(monkeypatch, tool: str, arguments: dict[str, Any], api: _Api):
    monkeypatch.setattr(df, "safe_request", api)
    monkeypatch.setattr(df, "_get_token", _token)
    executor = CallableToolExecutor()
    build_tools(token="tenant||client||secret", executor=executor)
    return await executor.execute_tool(ToolCall(id="c1", name=tool, arguments=arguments))


@pytest.mark.asyncio
async def test_a_mismatched_answer_is_resolved_through_the_exact_id_filter(monkeypatch):
    api = _Api(direct=_SCID, filtered=[_VA])
    result = await _run(monkeypatch, "get_defender_recommendation", {"recommendation_id": _VA_ID}, api)

    assert not result.is_error
    assert result.content.splitlines()[0] == f"Id: {_VA_ID}"
    assert "Update Acme Widget" in result.content
    assert "Recommended version: 4.2.1" in result.content
    assert "Recommended program: Acme Widget 4" in result.content
    assert "block mode" not in result.content
    assert api.calls[1]["params"] == {"$filter": f"id eq '{_VA_ID}'"}


@pytest.mark.asyncio
async def test_an_empty_filter_answer_is_an_error_naming_the_id(monkeypatch):
    api = _Api(direct=_SCID, filtered=[])
    result = await _run(monkeypatch, "get_defender_recommendation", {"recommendation_id": _VA_ID}, api)

    assert result.is_error
    assert _VA_ID in result.content
    assert "no recommendation" in result.content
    assert "block mode" not in result.content


@pytest.mark.asyncio
async def test_several_filter_matches_are_an_error(monkeypatch):
    api = _Api(direct=_SCID, filtered=[_VA, dict(_VA, id=_VA_ID.upper())])
    result = await _run(monkeypatch, "get_defender_recommendation", {"recommendation_id": _VA_ID}, api)

    assert result.is_error
    assert "2 recommendations" in result.content


@pytest.mark.asyncio
async def test_a_matching_id_keeps_the_direct_path_and_prints_the_id_first(monkeypatch):
    api = _Api(direct=dict(_VA, id=_VA_ID.upper()), filtered=[])
    result = await _run(monkeypatch, "get_defender_recommendation", {"recommendation_id": _VA_ID}, api)

    assert not result.is_error
    assert len(api.calls) == 1
    assert result.content.splitlines()[0] == f"Id: {_VA_ID.upper()}"
    assert result.content.splitlines()[1] == "Recommendation: Update Acme Widget"


@pytest.mark.asyncio
async def test_the_list_shows_the_recommended_version_and_program(monkeypatch):
    api = _Api(direct={}, filtered=[_VA, _SCID])
    result = await _run(monkeypatch, "list_defender_security_recommendations", {}, api)

    assert not result.is_error
    first, _, second = result.content.partition("scid-9999")
    assert "Recommended version: 4.2.1 | Recommended program: Acme Widget 4" in first
    assert "Recommended version" not in second
