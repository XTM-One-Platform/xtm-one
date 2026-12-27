"""A null object in a vendor's answer reads as an absent one, never as a failed tool call (#6803).

``x.get("key", {})`` falls back only when the key is missing: a key sent as ``null``
gives ``None``, and the next ``.get`` fails the whole answer. Each case runs a real
tool on such an answer and checks that everything else in it still comes back.
"""

from __future__ import annotations

from typing import Any

import httpx
import pytest

from app.integrations.providers import credly, github, hubspot, metabase, microsoft, notion, recorded_future
from app.tools.base import CallableToolExecutor, ToolCall

_EVENT = {
    "id": "EV1",
    "subject": "Weekly sync",
    "start": {"dateTime": "2026-10-07T17:00:00", "timeZone": "UTC"},
    "end": {"dateTime": "2026-10-07T18:00:00", "timeZone": "UTC"},
}
_NO_LINK_YET = {"value": [{**_EVENT, "isOnlineMeeting": True, "onlineMeeting": None}]}
_DASHBOARD = {
    "id": 1,
    "name": "Sales",
    "dashcards": [
        {"id": 10, "card_id": None, "card": None, "visualization_settings": {"text": "A heading"}},
        {"id": 11, "card_id": 5, "card": {"id": 5, "name": "Revenue"}},
    ],
}
_AGENTS = {"data": {"repository": {"suggestedActors": {"nodes": [{"id": "BOT1", "login": "copilot-swe-agent"}]}}}}
_BADGE = {"data": {"id": "B1", "issued_to": "Ada Lovelace", "badge_template": None}}

_CASES = [
    pytest.param(
        microsoft, "tok", "list_microsoft_online_meetings", {}, _NO_LINK_YET, "No online meetings found", id="meetings"
    ),
    pytest.param(
        microsoft,
        "tok",
        "list_microsoft_recent_transcripts",
        {},
        _NO_LINK_YET,
        "No online meetings found",
        id="transcripts",
    ),
    pytest.param(
        microsoft,
        "tok",
        "get_microsoft_calendar_event",
        {"event_id": "EV1"},
        {**_EVENT, "organizer": None, "attendees": [{"emailAddress": None, "status": {"response": "accepted"}}]},
        "Subject: Weekly sync",
        id="event-people",
    ),
    pytest.param(
        microsoft,
        "tok",
        "get_microsoft_calendar_event",
        {"event_id": "EV1"},
        {**_EVENT, "organizer": {"emailAddress": None}},
        "Subject: Weekly sync",
        id="event-organizer-address",
    ),
    pytest.param(
        microsoft,
        "tok",
        "get_microsoft_email",
        {"message_id": "M" * 60},
        {"id": "M1", "subject": "Quarter close", "flag": None, "body": {"content": "Hello"}},
        "Quarter close",
        id="email-flag",
    ),
    pytest.param(
        metabase,
        "https://metabase.example.com||key",
        "read_metabase_dashboard",
        {"dashboard_id": 1},
        _DASHBOARD,
        "Revenue (Card ID: 5",
        id="dashboard-text-card",
    ),
    pytest.param(
        hubspot,
        "pat-token",
        "list_hubspot_deals",
        {},
        {"results": [{"id": "7", "properties": {"dealname": "Renewal"}}], "paging": None},
        "Renewal",
        id="deals-paging",
    ),
    pytest.param(
        hubspot,
        "pat-token",
        "list_hubspot_deals",
        {},
        {"results": [{"id": "7", "properties": {"dealname": "Renewal"}}], "paging": {"next": None}},
        "Renewal",
        id="deals-last-page",
    ),
    pytest.param(
        recorded_future,
        "https://api.recordedfuture.com||tok",
        "triage_rf_indicators",
        {"context": "c2", "ips": "1.2.3.4"},
        {"data": {"results": [{"entity": {"name": "1.2.3.4", "type": "IpAddress"}, "verdict": True, "risk": None}]}},
        "MALICIOUS",
        id="triage-risk",
    ),
    pytest.param(
        github,
        "tok",
        "assign_coding_agent_to_issue",
        {"repo": "acme/app", "number": 3},
        {"data": None},
        "is not available as an assignee for acme/app",
        id="agent-lookup",
    ),
    pytest.param(
        github,
        "tok",
        "assign_coding_agent_to_issue",
        {"repo": "acme/app", "number": 3},
        [_AGENTS, {"data": None}],
        "Could not resolve IDs for issue #3",
        id="agent-issue",
    ),
    pytest.param(
        credly,
        "org||tok",
        "issue_credly_badge",
        {
            "badge_template_id": "T1",
            "recipient_email": "ada@example.com",
            "issued_to_first_name": "Ada",
            "issued_to_last_name": "Lovelace",
        },
        _BADGE,
        "Issued To: Ada Lovelace",
        id="issued-badge",
    ),
    pytest.param(
        notion,
        "tok",
        "list_notion_users",
        {},
        {"results": [{"id": "U1", "type": "person", "name": "Ada", "person": None}], "has_more": False},
        "Ada",
        id="notion-person",
    ),
]


async def _run(module: Any, token: str, tool: str, arguments: dict[str, Any]) -> Any:
    executor = CallableToolExecutor()
    module.build_tools(token, executor)
    return await executor.execute_tool(ToolCall(id="c1", name=tool, arguments=arguments))


@pytest.fixture
def answer(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Every request of the test gets the payload set here; a list is answered one by one."""
    box: dict[str, Any] = {}

    def _respond(_request: httpx.Request) -> httpx.Response:
        payload = box["payload"]
        return httpx.Response(200, json=payload.pop(0) if isinstance(payload, list) else payload)

    real_client = httpx.AsyncClient

    class _Client(real_client):  # type: ignore[misc, valid-type]
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            kwargs["transport"] = httpx.MockTransport(_respond)
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", _Client)
    return box


@pytest.mark.asyncio
@pytest.mark.parametrize(("module", "token", "tool", "arguments", "payload", "expected"), _CASES)
async def test_a_null_object_never_costs_the_answer(
    answer: dict[str, Any], module: Any, token: str, tool: str, arguments: dict[str, Any], payload: Any, expected: str
) -> None:
    answer["payload"] = list(payload) if isinstance(payload, list) else payload

    result = await _run(module, token, tool, arguments)

    assert not result.is_error, result.content
    assert expected in result.content


def test_a_text_card_keeps_its_place_when_a_dashboard_is_saved() -> None:
    """Metabase wants every card back on a save, those with no question behind them included."""
    kept = metabase._serialize_dashcard({"id": 10, "card_id": None, "card": None, "row": 3})

    assert (kept["id"], kept["card_id"], kept["row"]) == (10, None, 3)
