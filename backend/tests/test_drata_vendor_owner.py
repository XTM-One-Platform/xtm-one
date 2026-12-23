"""The Drata vendor reads show the vendor's security owner.

Both reads always asked Drata for the owner (``expand[]=vendorUser``) and then
dropped it, so an agent could not confirm the ``user_id`` it had just written.
"none" must mean Drata returned an empty owner: an answer without any owner key
says the owner is unknown instead.
"""

from __future__ import annotations

from typing import Any

import pytest

from app.integrations.providers import drata
from app.integrations.providers.drata import _common as drata_common
from app.tools.base import CallableToolExecutor, ToolCall, ToolResult

_TOKEN = "https://public-api.drata.com/public/v2||test-token"
_SALLY = {"id": 77, "email": "sally@example.com", "firstName": "Sally", "lastName": "Smith"}
_SALLY_SHOWN = "Security owner: Sally Smith (user 77, sally@example.com)"
_UNKNOWN_SHOWN = "Security owner: unknown (not returned by Drata)"


class _Resp:
    status_code = 200
    content = b"{}"

    def __init__(self, payload: dict[str, Any]) -> None:
        self._payload = payload

    def json(self) -> dict[str, Any]:
        return self._payload


def _patch(monkeypatch: pytest.MonkeyPatch, payload: dict[str, Any]) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []

    async def _fake_safe_request(
        _client: Any, method: str, url: str, _provider: str, _action: str, **kwargs: Any
    ) -> tuple[_Resp, None]:
        calls.append({"method": method, "url": url, "params": dict(kwargs.get("params") or {})})
        return _Resp(payload), None

    monkeypatch.setattr(drata_common, "safe_request", _fake_safe_request)
    return calls


async def _call(name: str, args: dict[str, Any]) -> ToolResult:
    executor = CallableToolExecutor()
    drata.build_tools(_TOKEN, executor)
    return await executor.execute_tool(ToolCall(id="c1", name=name, arguments=args))


_OWNER_CASES = [
    pytest.param({"user": _SALLY}, _SALLY_SHOWN, id="user"),
    pytest.param({"vendorUser": _SALLY}, _SALLY_SHOWN, id="vendor-user"),
    pytest.param({"user": None, "vendorUser": _SALLY}, _SALLY_SHOWN, id="user-null-vendor-user-set"),
    pytest.param(
        {"user": {"id": 77, "firstName": "Sally", "lastName": "Smith"}},
        "Security owner: Sally Smith (user 77)",
        id="no-email",
    ),
    pytest.param(
        {"user": {"id": 77, "email": "sally@example.com"}},
        "Security owner: sally@example.com (user 77)",
        id="no-name",
    ),
    pytest.param({"user": None}, "Security owner: none", id="null-owner"),
    pytest.param({"user": {}}, "Security owner: none", id="empty-owner"),
    pytest.param({}, _UNKNOWN_SHOWN, id="no-owner-key"),
    pytest.param({"user": 77}, "Security owner: unknown (unexpected answer from Drata)", id="not-a-person"),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(("owner", "shown"), _OWNER_CASES)
async def test_get_vendor_shows_the_security_owner(
    monkeypatch: pytest.MonkeyPatch, owner: dict[str, Any], shown: str
) -> None:
    calls = _patch(monkeypatch, {"id": 43, "name": "Acme", **owner})
    result = await _call("get_drata_vendor", {"vendor_id": 43})

    assert result.is_error is False
    assert shown in result.content.splitlines()
    assert "vendorUser" in calls[0]["params"]["expand[]"]


@pytest.mark.asyncio
@pytest.mark.parametrize(("owner", "shown"), _OWNER_CASES)
async def test_list_vendors_shows_the_security_owner(
    monkeypatch: pytest.MonkeyPatch, owner: dict[str, Any], shown: str
) -> None:
    calls = _patch(monkeypatch, {"data": [{"id": 43, "name": "Acme", **owner}], "pagination": {}})
    result = await _call("list_drata_vendors", {})

    assert result.is_error is False
    row = next(line for line in result.content.splitlines() if "[43] Acme" in line)
    assert shown in row.split(" | ")
    assert "vendorUser" in calls[0]["params"]["expand[]"]
    assert "vendorUserIds[]" not in calls[0]["params"]


@pytest.mark.asyncio
@pytest.mark.parametrize("user_id", [77, "77"])
async def test_list_vendors_filters_on_the_security_owner(monkeypatch: pytest.MonkeyPatch, user_id: int | str) -> None:
    calls = _patch(monkeypatch, {"data": [], "pagination": {}})
    result = await _call("list_drata_vendors", {"user_id": user_id})

    assert result.is_error is False
    assert calls[0]["params"]["vendorUserIds[]"] == [77]


@pytest.mark.asyncio
@pytest.mark.parametrize("user_id", ["sally", -1])
async def test_list_vendors_refuses_an_owner_that_is_not_a_user_id(
    monkeypatch: pytest.MonkeyPatch, user_id: int | str
) -> None:
    """A bad owner is refused: dropping the filter would list every vendor as theirs."""
    calls = _patch(monkeypatch, {"data": [], "pagination": {}})
    result = await _call("list_drata_vendors", {"user_id": user_id})

    assert "user_id must be a Drata user ID" in result.content
    assert calls == []
