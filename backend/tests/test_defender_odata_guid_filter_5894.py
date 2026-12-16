"""A GUID is a literal in the raw ``odata_filter`` of the MDE list tools (#5894).

``aadDeviceId`` is an Edm.Guid: Defender takes it compared with an unquoted
GUID only. The pre-check read a letter-led GUID (eac3c9db-...) as a property
name and refused it, and a quoted GUID reached Defender as an Edm.String and
failed with 400. A GUID is now a literal, and a quoted GUID compared with a
GUID-typed property is unquoted before the call, so both forms work.
"""

from __future__ import annotations

from typing import Any

import pytest

from app.integrations.providers import defender as df
from app.integrations.providers.defender import _odata_filter_error, _odata_unquote_guids, build_tools
from app.tools.base import CallableToolExecutor, ToolCall

LETTER_LED = "eac3c9db-999e-4ae9-a582-a1c394bae0aa"
DIGIT_LED = "5da55c80-1b2c-4d3e-8f90-a1b2c3d4e5f6"


class _StubResponse:
    def json(self) -> dict[str, Any]:
        return {"value": []}


class _Recorder:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    async def __call__(
        self, _client: Any, method: str, url: str, provider: str, op: str, **kwargs: Any
    ) -> tuple[_StubResponse, None]:
        self.calls.append({"method": method, "url": url, **kwargs})
        return _StubResponse(), None


async def _token(*_a: Any, **_k: Any) -> str:
    return "dummy-token"


async def _list_machines(monkeypatch: pytest.MonkeyPatch, arguments: dict[str, Any]) -> tuple[Any, _Recorder]:
    recorder = _Recorder()
    monkeypatch.setattr(df, "safe_request", recorder)
    monkeypatch.setattr(df, "_get_token", _token)
    executor = CallableToolExecutor()
    build_tools(token="tenant||client||secret", executor=executor)
    result = await executor.execute_tool(ToolCall(id="c1", name="list_defender_machines", arguments=arguments))
    return result, recorder


@pytest.mark.parametrize("guid", [LETTER_LED, DIGIT_LED, LETTER_LED.upper()])
def test_an_unquoted_guid_is_a_literal_not_a_property(guid: str) -> None:
    assert _odata_filter_error("machines", f"aadDeviceId eq {guid}") is None
    assert _odata_filter_error("machines", f"aadDeviceId eq {guid} and healthStatus eq 'Active'") is None


def test_refusals_are_unchanged_for_an_unknown_property_and_an_unsupported_function() -> None:
    refusal = _odata_filter_error("machines", f"osBuild eq 19045 and aadDeviceId eq {LETTER_LED}")
    assert refusal is not None and "property 'osBuild' cannot be filtered on" in refusal
    assert "eac3c9db" not in refusal
    refusal = _odata_filter_error("machines", f"contains(aadDeviceId,'{LETTER_LED}')")
    assert refusal is not None and "function 'contains()' is not supported" in refusal
    refusal = _odata_filter_error("machines", "deadbeef eq 1")
    assert refusal is not None and "property 'deadbeef' cannot be filtered on" in refusal


def test_a_quoted_guid_on_a_guid_property_is_unquoted() -> None:
    assert _odata_unquote_guids("machines", f"aadDeviceId eq '{LETTER_LED}'") == f"aadDeviceId eq {LETTER_LED}"
    assert _odata_unquote_guids("machines", f"'{LETTER_LED}' eq AadDeviceId") == f"{LETTER_LED} eq AadDeviceId"


def test_a_quoted_guid_on_a_string_property_stays_quoted() -> None:
    expression = f"computerDnsName eq '{LETTER_LED}' or aadDeviceId ne '{DIGIT_LED}'"
    assert _odata_unquote_guids("machines", expression) == (
        f"computerDnsName eq '{LETTER_LED}' or aadDeviceId ne {DIGIT_LED}"
    )
    assert _odata_unquote_guids("vulnerabilities", f"id eq '{LETTER_LED}'") == f"id eq '{LETTER_LED}'"


@pytest.mark.asyncio
@pytest.mark.parametrize("value", [LETTER_LED, f"'{LETTER_LED}'"])
async def test_list_machines_sends_the_guid_unquoted(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    result, recorder = await _list_machines(monkeypatch, {"odata_filter": f"aadDeviceId eq {value}"})

    assert not result.is_error
    assert recorder.calls[0]["params"]["$filter"] == f"aadDeviceId eq {LETTER_LED}"
