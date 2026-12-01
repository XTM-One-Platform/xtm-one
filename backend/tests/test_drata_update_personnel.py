"""Tests for ``update_drata_personnel`` (Drata ``PUT /personnel/{id}``), xtm-one #3347.

Drata answers 2xx and silently keeps the old value of some fields (a separation date on a
SERVICE_ACCOUNT record), and refuses SERVICE_ACCOUNT / OUT_OF_SCOPE without ``notHumanReason``.
The tool must name the fields Drata applied, report the ones it dropped, and refuse a not-human
status without a reason before any request. Fixtures use invented values: no person data.
"""

from __future__ import annotations

from typing import Any

import pytest

from app.integrations.providers import drata
from app.integrations.providers.drata import _common as drata_common
from app.tools.base import CallableToolExecutor, ToolCall

_TOKEN = "https://public-api.drata.com/public/v2||test-token"
_BASE = "https://public-api.drata.com/public/v2"


class _Resp:
    is_success = True
    status_code = 200

    def __init__(self, payload: dict[str, Any] | None) -> None:
        self._payload = payload

    def json(self) -> dict[str, Any]:
        if self._payload is None:
            raise ValueError("empty body")
        return self._payload


def _patch(monkeypatch: pytest.MonkeyPatch, responses: list[dict[str, Any] | None]) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []
    queue = list(responses)

    async def _fake_safe_request(
        client: Any, method: str, url: str, provider: str, action: str, **kwargs: Any
    ) -> tuple[_Resp, None]:
        calls.append({"method": method, "url": url, "json": kwargs.get("json")})
        return _Resp(queue.pop(0)), None

    monkeypatch.setattr(drata_common, "safe_request", _fake_safe_request)
    return calls


async def _call(args: dict[str, Any]) -> str:
    executor = CallableToolExecutor()
    drata.build_tools(_TOKEN, executor)
    result = await executor.execute_tool(ToolCall(id="c1", name="update_drata_personnel", arguments=args))
    return result.content


async def test_an_echoed_field_is_named_as_confirmed(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _patch(monkeypatch, [{"id": 7, "separatedAt": "2026-11-24T00:00:00.000Z"}])
    out = await _call({"personnel_id": 7, "separated_at": "2026-11-24"})
    assert calls == [{"method": "put", "url": f"{_BASE}/personnel/7", "json": {"separatedAt": "2026-11-24"}}]
    assert out == "Personnel 7 updated: separated_at 2026-11-24 confirmed."


async def test_a_field_drata_kept_is_reported_not_applied(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch(monkeypatch, [{"id": 7, "employmentStatus": "SERVICE_ACCOUNT", "separatedAt": None}])
    out = await _call({"personnel_id": 7, "separated_at": "2026-11-24"})
    assert "updated" not in out
    assert out == (
        "Personnel 7: Drata accepted the request but did not apply separated_at (sent 2026-11-24, now None)."
    )


async def test_an_empty_body_is_read_back(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _patch(monkeypatch, [None, {"id": 7, "jobTitle": "Old title"}])
    out = await _call({"personnel_id": 7, "job_title": "New title"})
    assert [c["method"] for c in calls] == ["put", "get"]
    assert calls[1]["url"] == f"{_BASE}/personnel/7"
    assert "did not apply job_title (sent New title, now Old title)" in out


async def test_a_not_human_status_without_a_reason_is_refused_before_any_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _patch(monkeypatch, [])
    for status in ("SERVICE_ACCOUNT", "out_of_scope"):
        out = await _call({"personnel_id": 7, "employment_status": status, "separated_at": "2026-11-24"})
        assert out.startswith(f"Error: employment_status {status.upper()} requires not_human_reason")
    assert calls == []


async def test_the_reason_is_sent_as_not_human_reason(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _patch(
        monkeypatch,
        [
            {
                "id": 7,
                "employmentStatus": "SERVICE_ACCOUNT",
                "notHumanReason": "Shared service mailbox",
                "separatedAt": "2026-11-24",
            }
        ],
    )
    out = await _call(
        {
            "personnel_id": 7,
            "employment_status": "SERVICE_ACCOUNT",
            "not_human_reason": "Shared service mailbox",
            "separated_at": "2026-11-24",
        }
    )
    assert calls[0]["json"] == {
        "employmentStatus": "SERVICE_ACCOUNT",
        "notHumanReason": "Shared service mailbox",
        "separatedAt": "2026-11-24",
    }
    assert out.startswith("Personnel 7 updated: ")
    assert "not_human_reason Shared service mailbox" in out


async def test_the_schema_carries_the_reason_and_the_status_enum() -> None:
    executor = CallableToolExecutor()
    tools = {t.name: t for t in drata.build_tools(_TOKEN, executor)}
    props = tools["update_drata_personnel"].input_schema["properties"]
    assert "not_human_reason" in props
    assert "SERVICE_ACCOUNT" in props["employment_status"]["enum"]
