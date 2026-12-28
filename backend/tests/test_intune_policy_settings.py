"""What the Intune policy and profile reads answer, and what they say is missing.

Graph v1.0 leaves settings out of a compliance policy without a word, so the
policy is read from beta. The tools run for real (``safe_request``,
``AutoRefreshClient``) against a fake Graph served through
``httpx.MockTransport``; the data is invented.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import httpx
import pytest

from app.core.failures import FailureKind
from app.integrations.providers import intune
from app.tools.base import CallableToolExecutor, ToolCall, ToolResult

BETA = "/beta/deviceManagement/deviceCompliancePolicies/p-1"
V1 = "/v1.0/deviceManagement/deviceCompliancePolicies/p-1"
PROFILE_V1 = "/v1.0/deviceManagement/deviceConfigurations/c-1"

V1_POLICY = {
    "@odata.type": "#microsoft.graph.androidWorkProfileCompliancePolicy",
    "id": "p-1",
    "displayName": "Android work profile",
    "passwordRequired": True,
    "passwordRequiredType": "deviceDefault",
    "passwordMinimumLength": None,
}
BETA_POLICY = {**V1_POLICY, "requiredPasswordComplexity": "high", "workProfileRequirePassword": True}


class FakeGraph:
    def __init__(self) -> None:
        self.answers: dict[str, httpx.Response | Exception] = {}
        self.paths: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.paths.append(request.url.path)
        answer = self.answers[request.url.path]
        if isinstance(answer, Exception):
            raise answer
        return httpx.Response(answer.status_code, headers=answer.headers, content=answer.content)


def _refusal(status: int, message: str = "Graph said no") -> httpx.Response:
    return httpx.Response(status, json={"error": {"code": "x", "message": message}})


@pytest.fixture
def graph(monkeypatch: pytest.MonkeyPatch) -> FakeGraph:
    fake = FakeGraph()
    real_client = httpx.AsyncClient

    class _Client(real_client):  # type: ignore[misc, valid-type]
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            kwargs["transport"] = httpx.MockTransport(fake)
            super().__init__(*args, **kwargs)

    async def _no_wait(_seconds: float) -> None:
        return None

    monkeypatch.setattr(httpx, "AsyncClient", _Client)
    monkeypatch.setattr(asyncio, "sleep", _no_wait)
    return fake


async def _run(tool: str, /, **arguments: Any) -> ToolResult:
    executor = CallableToolExecutor()
    intune.build_tools("tok", executor)
    return await executor.execute_tool(ToolCall(id="c1", name=tool, arguments=arguments))


async def _call(tool: str, /, **arguments: Any) -> str:
    return (await _run(tool, **arguments)).content


def _body(answer: str) -> dict[str, Any]:
    body: dict[str, Any] = json.loads(answer[answer.index("{") :])
    return body


@pytest.mark.asyncio
async def test_a_policy_shows_the_settings_only_beta_has(graph: FakeGraph) -> None:
    graph.answers = {BETA: httpx.Response(200, json=BETA_POLICY), V1: httpx.Response(200, json=V1_POLICY)}
    answer = await _call("intune_get_compliance_policy", policy_id="p-1")
    assert _body(answer) == BETA_POLICY
    assert answer.startswith("Compliance Policy: Android work profile\n")
    assert graph.paths == [BETA]


@pytest.mark.asyncio
@pytest.mark.parametrize("beta", [_refusal(400), _refusal(500), _refusal(503), httpx.ReadTimeout("slow")])
async def test_v1_answers_with_the_warning_first_when_beta_is_the_problem(
    graph: FakeGraph, beta: httpx.Response | Exception
) -> None:
    graph.answers = {BETA: beta, V1: httpx.Response(200, json=V1_POLICY)}
    answer = await _call("intune_get_compliance_policy", policy_id="p-1")
    assert answer.startswith("Warning: Microsoft Graph beta could not be read"), answer
    assert "may still be configured" in answer.splitlines()[0]
    assert _body(answer) == V1_POLICY


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("beta", "said"),
    [
        (_refusal(401), "authentication failed"),
        (_refusal(403), "Graph said no"),
        (_refusal(404), "resource not found"),
        (_refusal(429), "rate limit exceeded"),
        (httpx.ConnectError("no route"), "Error:"),
    ],
)
async def test_a_failure_that_is_the_answer_is_not_hidden_by_v1(
    graph: FakeGraph, beta: httpx.Response | Exception, said: str
) -> None:
    graph.answers = {BETA: beta, V1: httpx.Response(200, json=V1_POLICY)}
    answer = await _call("intune_get_compliance_policy", policy_id="p-1")
    assert answer.startswith("Error:") and said in answer, answer
    assert V1 not in graph.paths


@pytest.mark.asyncio
async def test_both_reads_failing_give_one_error(graph: FakeGraph) -> None:
    graph.answers = {BETA: _refusal(500), V1: _refusal(503)}
    result = await _run("intune_get_compliance_policy", policy_id="p-1")
    answer = result.content
    assert answer.count("Error:") == 1, answer
    assert "(503)" in answer and "beta failed first (HTTP 500)" in answer
    assert result.is_error and result.failure_kind is FailureKind.UNAVAILABLE


@pytest.mark.asyncio
async def test_a_credential_is_said_to_be_configured_and_never_shown(graph: FakeGraph) -> None:
    held = {
        "preSharedKey": "wifi-pass-1",
        "sharedSecret": "vpn-pass-2",
        "nested": [{"adminPassword": "local-pass-3", "accessTokens": ["tok-4"]}],
    }
    shown = {
        "requiredPasswordComplexity": "high",
        "passwordRequiredType": "numericComplex",
        "workProfileRequirePassword": True,
        "emptyKey": "",
        "unsetPassword": None,
        "pairs": [{"key": "ssid", "value": "Office"}],
    }
    body = {"displayName": "Mixed", **held, **shown}
    graph.answers = {BETA: httpx.Response(200, json=body), PROFILE_V1: httpx.Response(200, json=body)}
    for answer in (
        await _call("intune_get_compliance_policy", policy_id="p-1"),
        await _call("intune_get_config_profile", profile_id="c-1"),
    ):
        for secret in ("wifi-pass-1", "vpn-pass-2", "local-pass-3", "tok-4"):
            assert secret not in answer
        read = _body(answer)
        hidden = "[configured, value hidden]"
        assert read["preSharedKey"] == read["sharedSecret"] == hidden
        assert read["nested"] == [{"adminPassword": hidden, "accessTokens": [hidden]}]
        assert {name: read[name] for name in shown} == shown


@pytest.mark.asyncio
async def test_a_profile_says_first_that_v1_leaves_settings_out(graph: FakeGraph) -> None:
    graph.answers = {PROFILE_V1: httpx.Response(200, json={"id": "c-1", "displayName": "Wi-Fi"})}
    answer = await _call("intune_get_config_profile", profile_id="c-1")
    assert answer.startswith("Note: read from Microsoft Graph v1.0"), answer
    assert "\nConfiguration Profile: Wi-Fi\n" in answer
    assert graph.paths == [PROFILE_V1]


def test_the_descriptions_promise_what_is_returned() -> None:
    tools = {tool.name: tool.description for tool in intune.build_tools("tok", CallableToolExecutor())}
    assert "warning that settings may be missing" in tools["intune_get_compliance_policy"]
    assert "all configured settings" not in tools["intune_get_config_profile"]
    assert "may still be configured" in tools["intune_get_config_profile"]
