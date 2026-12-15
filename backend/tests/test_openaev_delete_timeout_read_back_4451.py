"""An OpenAEV delete that times out is re-read before it is answered (xtm-one #4451).

Under a parallel burst a simulation or atomic-test delete can outlive the 30 s
client timeout while OpenAEV applies it. The tool used to answer the transport
error as a failure; it now reads the object once: gone is a success, present
says the delete did not apply, and a failed re-read says the outcome is unknown.
"""

from __future__ import annotations

import httpx
import pytest
from app.integrations.http import format_network_error
from app.integrations.providers.openaev import (build_tools, simulations,
                                                testing)
from app.tools.base import CallableToolExecutor, ToolCall

TOKEN = "https://demo.openaev.io||test-token"

TIMEOUT = format_network_error(httpx.ReadTimeout("read timed out"), "OpenAEV", "delete simulation")
GONE = "Error: OpenAEV resource not found (404) while trying to re-read."
OTHER = "Error: Could not connect to OpenAEV while trying to re-read."


class _Resp:
    content = b"{}"

    def json(self):
        return {}


class _Api:
    """Answers each call from a script keyed by method."""

    def __init__(self, delete_err: str | None, get_err: str | None = None):
        self.calls: list[tuple[str, str]] = []
        self.answers = {"delete": delete_err, "get": get_err}

    async def __call__(self, base_url, headers, method, path, action, **kw):
        self.calls.append((method, path))
        err = self.answers.get(method)
        return (None, err) if err else (_Resp(), None)


async def _run(tool: str, arguments: dict) -> str:
    executor = CallableToolExecutor()
    build_tools(TOKEN, executor)
    result = await executor.execute_tool(ToolCall(id="call-del", name=tool, arguments=arguments))
    return result.content


CASES = [
    (simulations, "manage_openaev_simulation", {"action": "delete", "exercise_id": "e1"}, "/api/exercises/e1"),
    (testing, "manage_openaev_atomic_testing", {"action": "delete", "inject_id": "a1"}, "/api/atomic-testings/a1"),
]


@pytest.mark.parametrize(("module", "tool", "args", "path"), CASES)
async def test_a_timed_out_delete_whose_object_is_gone_is_a_success(monkeypatch, module, tool, args, path):
    api = _Api(TIMEOUT, GONE)
    monkeypatch.setattr(module, "_api", api)
    content = await _run(tool, args)
    assert api.calls == [("delete", path), ("get", path)]
    assert content.startswith("Deleted ")
    assert "confirmed by a re-read" in content
    assert "Error:" not in content


@pytest.mark.parametrize(("module", "tool", "args", "path"), CASES)
async def test_a_timed_out_delete_whose_object_is_present_says_so(monkeypatch, module, tool, args, path):
    api = _Api(TIMEOUT, None)
    monkeypatch.setattr(module, "_api", api)
    content = await _run(tool, args)
    assert api.calls == [("delete", path), ("get", path)]
    assert content.startswith("Error:")
    assert "still present" in content
    assert "Retry it once, alone" in content


@pytest.mark.parametrize(("module", "tool", "args", "path"), CASES)
async def test_a_failed_re_read_leaves_the_outcome_unknown(monkeypatch, module, tool, args, path):
    api = _Api(TIMEOUT, OTHER)
    monkeypatch.setattr(module, "_api", api)
    content = await _run(tool, args)
    assert "Outcome unknown" in content
    assert "before any retry" in content


@pytest.mark.parametrize(("module", "tool", "args", "path"), CASES)
async def test_a_delete_that_succeeds_first_time_is_unchanged(monkeypatch, module, tool, args, path):
    api = _Api(None)
    monkeypatch.setattr(module, "_api", api)
    content = await _run(tool, args)
    assert api.calls == [("delete", path)]
    assert content.startswith("Deleted ")
    assert "re-read" not in content


@pytest.mark.parametrize(("module", "tool", "args", "path"), CASES)
async def test_a_clear_refusal_is_not_re_read(monkeypatch, module, tool, args, path):
    api = _Api("Error: OpenAEV rejected the request to delete simulation — bad request.")
    monkeypatch.setattr(module, "_api", api)
    content = await _run(tool, args)
    assert api.calls == [("delete", path)]
    assert "bad request" in content
