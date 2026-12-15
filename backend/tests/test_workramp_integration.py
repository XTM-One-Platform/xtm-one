"""WorkRamp provider: credential, the operation table, paging, the write gate, summaries, webhooks.

The WorkRamp API is replayed from recorded answers (shapes of the public API
reference at developers.workramp.com, read 6 Dec 2026) through an httpx
MockTransport: no network.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Callable, Iterator
from types import SimpleNamespace
from typing import Any, cast
from urllib.parse import parse_qs

import httpx
import pytest
from app.api.v1 import webhooks as webhook_routes
from app.api.v1.integration_catalog import PROVIDER_CATALOG, build_dummy_token
from app.integrations.providers import workramp
from app.integrations.providers.workramp import _client, _tools
from app.integrations.providers.workramp._client import (build_workramp_token,
                                                         parse_workramp_token)
from app.integrations.providers.workramp.webhooks import (EVENT_TYPES,
                                                          TRIGGER_EVENTS,
                                                          is_delivery,
                                                          token_matches,
                                                          trigger_event)
from app.services.integration_read_only import (integration_tool_access,
                                                withhold_write_tools)
from app.services.integration_tools import PROVIDER_TOOLS
from app.tools.base import CallableToolExecutor, ToolDefinition
from fastapi import HTTPException
from starlette.datastructures import Headers, QueryParams

US = "https://app.workramp.com"
TOKEN = build_workramp_token(US, "acad-1", "wr-secret-token")

# Recorded shapes (developers.workramp.com, 6 Dec 2026).
CATALOG = [
    {
        "folderName": "08. Content Under Review - Imported or In Build",
        "universityName": None,
        "pathName": None,
        "itemType": "Guide",
        "itemName": "OpenCTI fundamentals",
        "itemLink": "https://app.workramp.com/guides/g-1",
        "createdDate": 1764547200000,
        "lastEditedDate": 1764979200000,
        "lastEditor": "Editor A",
        "originalAuthor": "Author A",
        "lastAssignedDate": None,
        "numAssignments": 0,
    },
    {
        "folderName": "Academy Training Content",
        "itemType": "Path",
        "itemName": "XTM Platform basics",
        "createdDate": 1759276800000,
        "lastEditedDate": 1762041600000,
        "lastAssignedDate": 1764460800000,
        "numAssignments": 12,
    },
    {
        "folderName": "Academy Training Content",
        "itemType": "Guide",
        "itemName": "OpenAEV first scenario",
        "createdDate": 1756684800000,
        "lastEditedDate": 1757289600000,
        "lastAssignedDate": None,
        "numAssignments": 0,
    },
]
GUIDES_PAGE_1 = {"page": 1, "per_page": 100, "has_more": True, "data": {"guides": [{"id": "g-1"}, {"id": "g-2"}]}}
GUIDES_PAGE_2 = {"page": 2, "per_page": 100, "has_more": False, "data": {"guides": [{"id": "g-3"}]}}
TRAININGS = {
    "page": 1,
    "per_page": 100,
    "has_more": False,
    "data": {"trainings": [{"id": "t-1", "type": "guide", "name": "XTM Platform basics", "created_at": 1759276800000}]},
}
ACADEMY_PATHS = {"page": 1, "per_page": 100, "has_more": False, "data": {"paths": []}}
PATH_ASSIGNMENTS = [
    {"id": "a-1", "isCompleted": True, "completedAt": 1764460800000, "createdAt": 1762041600000},
    {"id": "a-2", "isCompleted": False, "status": "overdue", "createdAt": 1762128000000},
    {"id": "a-3", "isCompleted": False, "completionPercentage": 40, "createdAt": 1762214400000},
    {"id": "a-4", "isCompleted": False, "completionPercentage": 0, "createdAt": 1762300800000},
]


class _Recorder:
    def __init__(self, routes: dict[str, object]) -> None:
        self.routes = routes
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        key = f"{request.method} {request.url.path}"
        answer = self.routes.get(key, self.routes.get(request.url.path))
        if isinstance(answer, list) and answer and isinstance(answer[0], httpx.Response):
            first: httpx.Response = answer.pop(0)
            return first
        if isinstance(answer, httpx.Response):
            return answer
        if callable(answer):
            return httpx.Response(200, json=answer(request))
        if answer is None:
            return httpx.Response(404, json={"message": "not found"})
        return httpx.Response(200, json=answer)


@pytest.fixture
def workramp_api(monkeypatch: pytest.MonkeyPatch) -> Iterator[Callable[[dict[str, object]], _Recorder]]:
    def _install(routes: dict[str, object]) -> _Recorder:
        recorder = _Recorder(routes)
        transport = httpx.MockTransport(recorder)

        def _http(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
            kwargs.pop("transport", None)
            return httpx.AsyncClient(*args, transport=transport, **kwargs)

        monkeypatch.setattr(_client, "egress_client", _http)
        return recorder

    yield _install


def _tools_for(token: str = TOKEN) -> tuple[list[ToolDefinition], CallableToolExecutor]:
    executor = CallableToolExecutor()
    return workramp.build_tools(token, executor), executor


async def _call(executor: CallableToolExecutor, name: str, **kwargs: Any) -> Any:
    handler = executor.handler(name)
    assert handler is not None, name
    return await handler(**kwargs)


def _payload(out: str) -> Any:
    """The JSON a tool rendered after its title line."""
    return json.loads(out.split("\n", 1)[1])


# --- credential ------------------------------------------------------------------


def test_token_round_trip_keeps_a_token_with_separators() -> None:
    creds = parse_workramp_token(build_workramp_token("https://app.eu.workramp.com", " acad ", "a||b"))
    assert (creds.base_url, creds.academy_id, creds.api_token) == ("https://app.eu.workramp.com", "acad", "a||b")


def test_token_from_config_reads_region_and_academy() -> None:
    creds = parse_workramp_token(workramp.token_from_config("tok", {"region": "EU", "academy_id": "a-9"}))
    assert (creds.base_url, creds.academy_id, creds.api_token) == ("https://app.eu.workramp.com", "a-9", "tok")
    assert parse_workramp_token(workramp.token_from_config("tok", None)).base_url == US


def test_an_unknown_host_never_receives_the_token() -> None:
    assert parse_workramp_token(build_workramp_token("https://evil.example", "", "tok")).base_url == US


async def test_every_call_carries_the_bearer_token(workramp_api: Any) -> None:
    rec = workramp_api({"/api/v1/groups": [{"id": 1, "name": "Sales"}]})
    _, executor = _tools_for()
    out = await _call(executor, "list_workramp_groups")
    assert "Sales" in out
    assert rec.requests[0].headers["Authorization"] == "Bearer wr-secret-token"
    assert rec.requests[0].url.host == "app.workramp.com"


async def test_a_missing_token_is_named_at_call_time(workramp_api: Any) -> None:
    rec = workramp_api({})
    _, executor = _tools_for(build_workramp_token(US, "", ""))
    out = await _call(executor, "list_workramp_groups")
    assert out.startswith("Error:") and "API token" in out
    assert rec.requests == []


async def test_validate_connection_reads_users_then_the_academy(workramp_api: Any) -> None:
    rec = workramp_api({"/api/v1/users": [{"id": 1}], "/api/v1/academies/acad-1/trainings": TRAININGS})
    ok, message = await workramp.validate_connection(TOKEN)
    assert ok and "acad-1" in message
    assert [r.url.path for r in rec.requests] == ["/api/v1/users", "/api/v1/academies/acad-1/trainings"]


async def test_validate_connection_names_a_refused_token(workramp_api: Any) -> None:
    workramp_api({"/api/v1/users": httpx.Response(401, json={"message": "unauthorized"})})
    ok, message = await workramp.validate_connection(TOKEN)
    assert not ok and "wr-secret-token" not in message
    assert "https://app.eu.workramp.com" in message
    assert "refused the API token" in message and "region" in message


async def test_validate_connection_does_not_call_a_non_auth_failure_a_refusal(workramp_api: Any) -> None:
    workramp_api({"/api/v1/users": httpx.Response(404, json={"message": "no route"})})
    ok, message = await workramp.validate_connection(TOKEN)
    assert not ok and message.startswith("WorkRamp did not answer on ")
    assert "refused" not in message and "region" not in message and ".." not in message


async def test_the_eu_region_calls_the_eu_host(workramp_api: Any) -> None:
    rec = workramp_api({"/api/v1/item_folders": [{"id": 1, "name": "Academy Training Content"}]})
    _, executor = _tools_for(workramp.token_from_config("tok", {"region": "eu"}))
    await _call(executor, "list_workramp_item_folders")
    assert rec.requests[0].url.host == "app.eu.workramp.com"


# --- the operation table ---------------------------------------------------------------


def test_operation_names_are_unique_and_every_tool_is_built() -> None:
    defs, executor = _tools_for()
    names = [d.name for d in defs]
    assert len(names) == len(set(names)) == len(workramp.operations()) + 2
    assert {"get_workramp_content_summary", "get_workramp_content_progress"} <= set(names)
    for name in names:
        assert executor.handler(name) is not None, name


def test_read_or_write_follows_the_http_method() -> None:
    defs, _ = _tools_for()
    by_name = {d.name: d for d in defs}
    for op in workramp.operations():
        expected = "read" if op.method == "GET" else "write"
        assert integration_tool_access(op.name) == expected, op.name
        assert by_name[op.name].always_ask is (expected == "write"), op.name
    for name in ("get_workramp_content_summary", "get_workramp_content_progress"):
        assert integration_tool_access(name) == "read"
        assert not by_name[name].always_ask


def test_a_read_only_binding_withholds_every_write() -> None:
    defs, executor = _tools_for()
    kept = withhold_write_tools(defs, executor, integration_label="WorkRamp")
    writes = {op.name for op in workramp.operations() if op.method != "GET"}
    assert writes and not {d.name for d in kept} & writes


async def test_all_pages_reads_every_page(workramp_api: Any) -> None:
    pages = [httpx.Response(200, json=GUIDES_PAGE_1), httpx.Response(200, json=GUIDES_PAGE_2)]
    rec = workramp_api({"/api/v1/guides": pages})
    _, executor = _tools_for()
    out = await _call(executor, "list_workramp_guides", all_pages=True)
    assert [g["id"] for g in _payload(out)] == ["g-1", "g-2", "g-3"]
    assert [parse_qs(r.url.query.decode())["page"] for r in rec.requests] == [["1"], ["2"]]


async def test_an_academy_tool_uses_the_configured_academy(workramp_api: Any) -> None:
    rec = workramp_api({"/api/v1/academies/acad-1/trainings": TRAININGS})
    _, executor = _tools_for()
    out = await _call(executor, "list_workramp_academy_trainings")
    assert "XTM Platform basics" in out
    assert rec.requests[0].url.path == "/api/v1/academies/acad-1/trainings"


async def test_an_academy_tool_without_an_academy_is_refused(workramp_api: Any) -> None:
    rec = workramp_api({})
    _, executor = _tools_for(build_workramp_token(US, "", "tok"))
    out = await _call(executor, "list_workramp_academy_trainings")
    assert out.startswith("Error: no academy id")
    assert rec.requests == []


async def test_epoch_dates_are_answered_in_iso(workramp_api: Any) -> None:
    workramp_api({"/api/v1/content_catalog": CATALOG})
    _, executor = _tools_for()
    out = await _call(executor, "get_workramp_content_catalog")
    assert "2025-12-06T00:00:00Z" in out


async def test_a_write_is_sent_once_with_its_body(workramp_api: Any) -> None:
    rec = workramp_api({"POST /api/v1/paths/p-1/assignments": [httpx.Response(503, json={})]})
    _, executor = _tools_for()
    out = await _call(executor, "assign_workramp_path", path_id="p-1", email="learner@example.com")
    assert out.startswith("Error")
    assert len(rec.requests) == 1
    assert json.loads(rec.requests[0].content)["email"] == "learner@example.com"


async def test_assigning_without_a_learner_is_refused_before_the_call(workramp_api: Any) -> None:
    rec = workramp_api({})
    _, executor = _tools_for()
    out = await _call(executor, "assign_workramp_path", path_id="p-1")
    assert out == "Error: give userId or email."
    assert rec.requests == []


# --- summaries ---------------------------------------------------------------------------------


async def test_summary_per_folder_counts_unassigned_and_academy_items(workramp_api: Any) -> None:
    workramp_api(
        {
            "/api/v1/content_catalog": CATALOG,
            "/api/v1/academies/acad-1/trainings": TRAININGS,
            "/api/v1/academies/acad-1/paths": ACADEMY_PATHS,
        }
    )
    _, executor = _tools_for()
    summary = _payload(await _call(executor, "get_workramp_content_summary"))
    assert summary["items"] == 3 and summary["folders"] == 2 and summary["never_assigned"] == 2
    by_folder = {g["folder"]: g for g in summary["by_folder"]}
    academy = by_folder["Academy Training Content"]
    assert academy["items"] == 2 and academy["assignments"] == 12 and academy["in_academy"] == 1
    assert academy["by_type"] == {"path": 1, "guide": 1}
    assert academy["last_assigned"] == "2025-11-30T00:00:00Z"
    review = by_folder["08. Content Under Review - Imported or In Build"]
    assert review["never_assigned"] == 1 and review["last_edited"] == "2025-12-06T00:00:00Z"


async def test_summary_per_item_with_a_folder_and_a_window(workramp_api: Any) -> None:
    workramp_api({"/api/v1/content_catalog": CATALOG})
    _, executor = _tools_for(build_workramp_token(US, "", "tok"))
    summary = _payload(
        await _call(executor, "get_workramp_content_summary", group_by="item", folder="academy", since="2025-10-01")
    )
    assert [row["name"] for row in summary["rows"]] == ["XTM Platform basics"]
    assert "in_academy" not in summary["rows"][0]


async def test_progress_rolls_assignments_up(workramp_api: Any) -> None:
    workramp_api({"/api/v1/paths/p-1/assignments": PATH_ASSIGNMENTS})
    _, executor = _tools_for()
    progress = _payload(await _call(executor, "get_workramp_content_progress", content_type="path", content_id="p-1"))
    assert (progress["assigned"], progress["completed"], progress["overdue"]) == (4, 1, 1)
    assert (progress["in_progress"], progress["not_started"]) == (1, 1)
    assert progress["completion_rate_percent"] == 25.0
    assert progress["last_completed"] == "2025-11-30T00:00:00Z"


async def test_progress_refuses_an_unknown_type(workramp_api: Any) -> None:
    workramp_api({})
    _, executor = _tools_for()
    out = await _call(executor, "get_workramp_content_progress", content_type="video", content_id="x")
    assert out.startswith("Error: content_type is one of")


# --- webhooks -----------------------------------------------------------------------------------


_DELIVERY = json.dumps(
    {
        "eventType": "assignmentCompleted.guide",
        "timestamp": 1765000000000,
        "user": {"id": "u-1", "email": "learner@example.com"},
        "guide": {"id": "g-1", "displayTitle": "OpenCTI fundamentals"},
        "guideAssignment": {"id": "a-1", "status": "completed"},
    }
).encode()


def test_trigger_event_keys() -> None:
    assert trigger_event("assignmentCompleted.guide") == "workramp_assignment_completed_guide"
    assert trigger_event("eventSession.attendee.statusChanged") == "workramp_event_session_attendee_status_changed"
    assert trigger_event("contentEnrolmment.resource") == "workramp_content_enrollment_resource"
    assert len(set(TRIGGER_EVENTS.values())) == len(EVENT_TYPES)


def test_is_delivery() -> None:
    assert is_delivery(json.loads(_DELIVERY))
    assert is_delivery({"eventType": "contentEnrolmment.resource", "timestamp": 1, "user": {}})
    assert not is_delivery({"eventType": "assignmentCompleted.guide", "timestamp": 1})
    assert not is_delivery({"eventType": "somethingElse", "timestamp": 1, "user": {}})
    assert not is_delivery({"eventType": "userCreated", "timestamp": True, "user": {}})


def test_token_matches_never_accepts_an_empty_side() -> None:
    assert token_matches("abc", "abc")
    assert not token_matches("", "abc")
    assert not token_matches("abc", "")
    assert not token_matches("abd", "abc")


class _Session:
    """``async_session()`` answering every query with the WorkRamp integration row."""

    def __init__(self, row: object) -> None:
        self._row = row

    async def __aenter__(self) -> _Session:
        return self

    async def __aexit__(self, *_exc: object) -> bool:
        return False

    async def execute(self, *_args: object, **_kwargs: object) -> SimpleNamespace:
        return SimpleNamespace(scalar_one_or_none=lambda: self._row)


class _ReachedError(Exception):
    """The delivery passed the token gate and reached the dedup cache."""


class _Delivery(SimpleNamespace):
    async def body(self) -> bytes:
        return cast(bytes, self._body)


def _serve(monkeypatch: pytest.MonkeyPatch, config: dict[str, Any] | None) -> None:
    row = SimpleNamespace(id=uuid.uuid4(), provider="workramp", extra_config_enc="enc" if config is not None else None)
    monkeypatch.setattr(webhook_routes, "async_session", lambda: _Session(row))
    monkeypatch.setattr(webhook_routes, "decrypt_value", lambda _enc: json.dumps(config or {}))

    async def _claim(*_args: object, **_kwargs: object) -> None:
        raise _ReachedError

    monkeypatch.setattr(webhook_routes, "_claim_webhook_dedup_slot", _claim)


def _request(query: str = "", headers: dict[str, str] | None = None) -> _Delivery:
    return _Delivery(
        headers=Headers(headers or {}),
        query_params=QueryParams(query),
        _body=_DELIVERY,
        method="POST",
        url=f"https://xtm.example/api/hooks/integrations/x{'?' + query if query else ''}",
    )


@pytest.mark.parametrize(
    ("config", "query", "headers"),
    [
        (None, "", None),
        ({"region": "us"}, "token=anything", None),
        ({"webhook_token": "t0ken-long-enough"}, "", None),
        ({"webhook_token": "t0ken-long-enough"}, "token=wrong", None),
        ({"webhook_token": "t0ken-long-enough"}, "", {"X-Webhook-Token": "wrong"}),
    ],
)
async def test_a_delivery_without_the_integration_token_is_refused(
    monkeypatch: pytest.MonkeyPatch, config: dict[str, Any] | None, query: str, headers: dict[str, str] | None
) -> None:
    _serve(monkeypatch, config)
    with pytest.raises(HTTPException) as exc_info:
        await webhook_routes.receive_integration_webhook(str(uuid.uuid4()), cast(Any, _request(query, headers)))
    assert exc_info.value.status_code == 401


@pytest.mark.parametrize(
    ("query", "headers"),
    [("token=t0ken-long-enough", None), ("", {"X-Webhook-Token": "t0ken-long-enough"})],
)
async def test_a_delivery_with_the_integration_token_passes_the_gate(
    monkeypatch: pytest.MonkeyPatch, query: str, headers: dict[str, str] | None
) -> None:
    _serve(monkeypatch, {"webhook_token": "t0ken-long-enough"})
    with pytest.raises(_ReachedError):
        await webhook_routes.receive_integration_webhook(str(uuid.uuid4()), cast(Any, _request(query, headers)))


# --- catalog -----------------------------------------------------------------------------------


def test_catalog_entry_events_and_dispatcher() -> None:
    entry = cast(dict[str, Any], PROVIDER_CATALOG["workramp"])
    assert set(entry["extra_fields"]) == {"region", "academy_id", "webhook_token"}
    available = cast(list[dict[str, Any]], entry["available_events"])
    assert {e["event"] for e in available} == set(TRIGGER_EVENTS.values())
    assert all("eventType" in e["filter_keys"] for e in available)
    assert PROVIDER_TOOLS["workramp"] is workramp.build_tools
    assert parse_workramp_token(build_dummy_token("workramp")).missing() == []
    assert _tools.MAX_ANSWER_CHARS > 0
