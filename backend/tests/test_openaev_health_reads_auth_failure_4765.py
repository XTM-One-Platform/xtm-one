"""#4765: an OpenAEV health read refused for authentication is recorded by the
run's auth guard (the OpenAEV twin of OpenCTI's #4134).

The health reads used to put a label in front of the error ``format_http_error``
renders ("OpenAEV expectations due: Error: OpenAEV access denied ..."). With the
label first, ``is_auth_failure_result`` read the result as data,
``AuthGuardedExecutor`` called ``note_answer`` and the run's coverage put
openaev in ``readable`` while nothing was read.
"""

from __future__ import annotations

from typing import Any

import httpx
import pytest
from app.integrations.http import format_http_error
from app.integrations.providers.openaev import _common as openaev_common
from app.integrations.providers.openaev import build_tools, health_reads
from app.services.integration_auth_guard import (AuthGuardedExecutor,
                                                 IntegrationAuthGuard,
                                                 auth_failure_status,
                                                 auth_failures_line)
from app.tools.base import (CallableToolExecutor, ToolCall,
                            is_auth_failure_result, looks_like_tool_error)

TOKEN = "https://demo.openaev.io||test-token"


def _forbidden(action: str) -> str:
    """The 403 ``_api`` returns, as ``format_http_error`` renders it."""
    resp = httpx.Response(403, json={"message": "Forbidden"}, request=httpx.Request("GET", "https://x/api"))
    return format_http_error(resp, "OpenAEV", action)


class _Resp:
    def __init__(self, body: Any) -> None:
        self._body = body

    def json(self) -> Any:
        return self._body


class _Api:
    """``/api/me`` answers an admin; *ok* paths answer their body; every other path is a 403."""

    def __init__(self, ok: dict[str, Any] | None = None) -> None:
        self.ok = ok or {}

    async def __call__(
        self, base_url: str, headers: Any, method: str, path: str, action: str, **kwargs: Any
    ) -> tuple[_Resp | None, str | None]:
        if path == "/api/me":
            return _Resp({"user_admin": True}), None
        if path in self.ok:
            return _Resp(self.ok[path]), None
        return None, _forbidden(action)


def _guarded(monkeypatch: pytest.MonkeyPatch, fake: _Api) -> tuple[IntegrationAuthGuard, AuthGuardedExecutor]:
    monkeypatch.setattr(health_reads, "_api", fake)
    monkeypatch.setattr(openaev_common, "_api", fake)
    inner = CallableToolExecutor()
    defs = build_tools(TOKEN, inner)
    guard = IntegrationAuthGuard()
    return guard, AuthGuardedExecutor(inner, defs, guard)


def test_the_label_used_to_hide_the_403_and_the_guard_now_reads_through_it() -> None:
    err = _forbidden("read expectations due")
    assert is_auth_failure_result(err)
    # Defence in depth in base.py: a short label before an "Error: ..." statement.
    assert is_auth_failure_result("OpenAEV expectations due: " + err)
    assert auth_failure_status("OpenAEV expectations due: " + err) == "403"


def test_a_labelled_error_that_is_not_an_auth_failure_is_not_one() -> None:
    assert not is_auth_failure_result("Scenarios: Error: OpenAEV request timed out while trying to count scenarios.")
    # A field of a longer result that quotes the words stays data.
    assert not is_auth_failure_result("Notes: Error: access denied for the old account\nTotal: 3 rows read")


@pytest.mark.parametrize(
    "name",
    [
        "list_openaev_expectations_due",
        "get_openaev_error_rate",
        "get_openaev_data_health",
        "get_openaev_platform_health",
    ],
)
async def test_a_health_read_refused_with_403_is_recorded_forbidden(monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    guard, executor = _guarded(monkeypatch, _Api())

    result = await executor.execute_tool(ToolCall(id="c", name=name, arguments={}))

    assert looks_like_tool_error(result.content), result.content
    assert result.content.startswith("Error: OpenAEV access denied"), result.content
    assert is_auth_failure_result(result.content)
    assert auth_failure_status(result.content) == "403"
    assert result.auth_failure_recorded == "openaev 403"
    failures = guard.failures()
    assert [(f["integration"], f["status"], f["first_tool"]) for f in failures] == [("openaev", "403", name)]
    coverage = guard.coverage()
    assert coverage["forbidden"] == ["openaev"]
    assert "openaev" not in coverage["readable"]
    line = auth_failures_line(failures)
    assert "openaev 403 (no data read" in line


async def test_the_expectations_403_after_an_answered_openaev_call_is_partial(monkeypatch: pytest.MonkeyPatch) -> None:
    guard, executor = _guarded(monkeypatch, _Api({"/api/settings": {}, "/api/tenant-settings": {}}))

    first = await executor.execute_tool(ToolCall(id="1", name="get_openaev_platform_health", arguments={}))
    assert first.content.startswith("OpenAEV platform health:")
    await executor.execute_tool(ToolCall(id="2", name="list_openaev_expectations_due", arguments={}))

    coverage = guard.coverage()
    assert coverage["partial"] == ["openaev"]
    assert coverage["forbidden"] == []
    assert "openaev" not in coverage["readable"]
