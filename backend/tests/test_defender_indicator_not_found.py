"""A Defender indicator lookup that finds no record is an answer, not a tool error (#4846).

``get_defender_file_info``, ``get_defender_file_stats``, ``get_defender_ip_stats``
and ``get_defender_domain_stats`` answer an HTTP 404 ("Defender has no record of
this indicator in this tenant") as a plain result without the ``Error:`` prefix,
so the call is not an error (no tool_error friction, nothing the failure brake
counts). A 403 or a 500 keeps the error path unchanged, and a 200 renders the
record as before.
"""

from __future__ import annotations

from typing import Any

import httpx
import pytest

from app.integrations.providers import defender as df
from app.integrations.providers.defender import build_tools
from app.tools.base import CallableToolExecutor, ToolCall

_MDE = "https://api.securitycenter.microsoft.com/api"

_CASES = [
    ("get_defender_file_info", {"file_hash": "a" * 40}, f"/files/{'a' * 40}", "a" * 40),
    ("get_defender_file_stats", {"file_hash": "b" * 40}, f"/files/{'b' * 40}/stats", "b" * 40),
    ("get_defender_ip_stats", {"ip_address": "203.0.113.7"}, "/ips/203.0.113.7/stats", "203.0.113.7"),
    ("get_defender_domain_stats", {"domain": "example.org"}, "/domains/example.org/stats", "example.org"),
]


class _Client:
    def __init__(self, status: int, body: dict[str, Any]):
        self.status, self.body = status, body
        self.urls: list[str] = []

    async def __aenter__(self) -> _Client:
        return self

    async def __aexit__(self, *_a: Any) -> None:
        return None

    async def request(self, method: str, url: str, **_kwargs: Any) -> httpx.Response:
        self.urls.append(url)
        return httpx.Response(self.status, json=self.body, request=httpx.Request(method, url))


async def _token() -> str:
    return "dummy-token"


async def _run(monkeypatch, client: _Client, tool: str, args: dict[str, str]):
    monkeypatch.setattr(df, "egress_client", lambda **_kw: client)
    monkeypatch.setattr(df, "_get_token", lambda *a, **k: _token())
    executor = CallableToolExecutor()
    build_tools(token="tenant||client||secret", executor=executor)
    return await executor.execute_tool(ToolCall(id="call-1", name=tool, arguments=args))


@pytest.mark.asyncio
@pytest.mark.parametrize(("tool", "args", "path", "indicator"), _CASES)
async def test_a_404_is_a_no_record_answer(monkeypatch, tool, args, path, indicator):
    client = _Client(404, {"error": {"code": "ResourceNotFound", "message": "not found"}})
    result = await _run(monkeypatch, client, tool, args)

    assert client.urls == [f"{_MDE}{path}"]
    assert not result.is_error
    assert not result.content.startswith("Error")
    assert result.content.startswith(f"No Defender record for {indicator} in this tenant (org prevalence: 0).")
    assert "Defender keeps a limited history" in result.content


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [403, 500])
@pytest.mark.parametrize(("tool", "args", "path", "indicator"), _CASES)
async def test_other_failures_stay_errors(monkeypatch, status, tool, args, path, indicator):
    client = _Client(status, {"error": {"code": "Denied", "message": "nope"}})
    result = await _run(monkeypatch, client, tool, args)

    assert result.is_error
    assert result.content.startswith("Error")
    assert "No Defender record" not in result.content


@pytest.mark.asyncio
async def test_a_200_still_renders_the_stats(monkeypatch):
    client = _Client(
        200,
        {"sha1": "c" * 40, "orgPrevalence": 3, "globalPrevalence": 120, "topFileNames": ["a.exe", "b.exe"]},
    )
    result = await _run(monkeypatch, client, "get_defender_file_stats", {"file_hash": "c" * 40})

    assert not result.is_error
    assert result.content.startswith(f"File stats for {'c' * 40}:")
    assert "Org prevalence: 3" in result.content
    assert "Top file names: a.exe, b.exe" in result.content
