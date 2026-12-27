# SPDX-License-Identifier: Apache-2.0

"""#6849: the NodeZero provider on the documented answers: its login, its tools, what it never shows or starts."""

from __future__ import annotations

import inspect
import json
import uuid
from collections.abc import Callable
from typing import Any

import httpx
import pytest
from fastapi import HTTPException
from starlette.requests import Request

from app.api.v1 import webhooks
from app.integrations.providers.horizon3 import _common, build_tools, reads
from app.integrations.providers.horizon3 import webhooks as tripwires
from app.tools.base import CallableToolExecutor, ToolDefinition

#: A planted value the tests look for.
SECRET = "Summ3r-2026-secret"
#: The parameters a tool checks before the approval, although its schema leaves them optional or free text.
FORMED = {"cron_expression": "0 3 * * *", "op_template_uuid": "t-1"}


class _Api:
    """The gateway: it answers the login and hands each document to the test."""

    def __init__(self, answer: Callable[[str, dict[str, Any]], httpx.Response]) -> None:
        self.answer, self.logins = answer, 0
        self.sent: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        if request.url.path.endswith("/auth"):
            self.logins += 1
            return httpx.Response(200, json={"token": f"jwt-{self.logins}"})
        self.sent.append(body["query"])
        return self.answer(body["query"], body["variables"])


def _tools(
    monkeypatch: pytest.MonkeyPatch, answer: Callable[[str, dict[str, Any]], httpx.Response]
) -> tuple[_Api, CallableToolExecutor, dict[str, ToolDefinition]]:
    api = _Api(answer)
    client = lambda **_kw: httpx.AsyncClient(transport=httpx.MockTransport(api))  # noqa: E731
    monkeypatch.setattr(_common, "egress_client", client)
    executor = CallableToolExecutor()
    definitions = build_tools(f"us||{uuid.uuid4()}", executor)
    return api, executor, {d.name: d for d in definitions}


async def _run(executor: CallableToolExecutor, name: str, **arguments: Any) -> str:
    handler = executor.handler(name)
    assert handler is not None
    said = handler(**arguments)
    return str(await said if inspect.isawaitable(said) else said)


def _data(**data: Any) -> httpx.Response:
    return httpx.Response(200, json={"data": data})


def _arguments(definition: ToolDefinition) -> dict[str, Any]:
    """A value for every required parameter, and the switch that makes the call a launch."""
    properties = definition.input_schema.get("properties", {})
    samples: dict[str, Any] = {"integer": 1, "number": 1, "boolean": True, "array": ["x"], "object": {}}
    wanted = {
        name: (properties[name].get("enum") or [samples.get(properties[name].get("type"), "x")])[0]
        for name in definition.input_schema.get("required", [])
    }
    switch = definition.starts_test.when if definition.starts_test else ""
    wanted.update({name: value for name, value in FORMED.items() if name in properties})
    return {**wanted, **({switch: samples.get(properties[switch].get("type"), "x")} if switch else {})}


async def test_an_expired_token_is_renewed_once_and_the_call_answers(monkeypatch: pytest.MonkeyPatch) -> None:
    answers = [httpx.Response(200, json={"message": "The incoming token has expired"}), _data(ok=True)]
    api, _executor, _definitions = _tools(monkeypatch, lambda *_a: answers.pop(0))
    client = _common.NodeZeroClient(f"eu||{uuid.uuid4()}")
    assert (await client.call("query { hello }", {}, "say hello")).data == {"ok": True}
    assert api.logins == 2 and len(api.sent) == 2


async def test_a_token_refused_twice_stops(monkeypatch: pytest.MonkeyPatch) -> None:
    api, _executor, _definitions = _tools(monkeypatch, lambda *_a: httpx.Response(401, json={}))
    found = await _common.NodeZeroClient(f"au||{uuid.uuid4()}").call("query { hello }", {}, "say hello")
    assert found.data is None and "authenticate" in str(found.error) and len(api.sent) == 2


@pytest.mark.parametrize("page", reads.PAGES, ids=lambda p: p.tool)
async def test_a_list_tool_shows_its_rows_and_no_secret(monkeypatch: pytest.MonkeyPatch, page: Any) -> None:
    row = {"uuid": "row-1", **dict.fromkeys(_common.SECRET_FIELDS, SECRET)}

    def _answer(document: str, _variables: dict[str, Any]) -> httpx.Response:
        return _data(**{page.query: {page.items: [row]}})

    api, executor, definitions = _tools(monkeypatch, _answer)
    said = await _run(executor, page.tool, **_arguments(definitions[page.tool]))
    assert "row-1" in said and SECRET not in said
    assert not any(field in document.split() for document in api.sent for field in _common.SECRET_FIELDS)


async def test_an_error_answer_is_an_error_never_an_empty_list(monkeypatch: pytest.MonkeyPatch) -> None:
    refused = httpx.Response(200, json={"data": None, "errors": [{"message": "[403] You are not authorized"}]})
    _api, executor, definitions = _tools(monkeypatch, lambda *_a: refused)
    page = reads.PAGES[0]
    said = await _run(executor, page.tool, **_arguments(definitions[page.tool]))
    assert said.startswith("Error") and "not authorized" in said


@pytest.mark.parametrize(
    "document",
    [
        "mutation { create_op(schedule_op_form: {}) { op { op_id } } }",
        'query A { hello } mutation B { end_op(op_id: "1") { op_id } }',
        "# a note\nmutation { hello }",
        "subscription { hello }",
        "query { credentials_page { credentials { cleartext } } }",
        'query { op(op_id: "1") { shown: nodezero_script_url } }',
        "not graphql {",
    ],
)
async def test_the_query_tool_sends_no_change_and_asks_no_secret(
    monkeypatch: pytest.MonkeyPatch, document: str
) -> None:
    api, executor, _definitions = _tools(monkeypatch, lambda *_a: _data(hello="world"))
    assert (await _run(executor, "query_nodezero_graphql", query=document)).startswith("Error")
    assert api.sent == [] and api.logins == 0


async def test_the_query_tool_runs_a_query_and_drops_a_secret_it_answers(monkeypatch: pytest.MonkeyPatch) -> None:
    _api, executor, _definitions = _tools(monkeypatch, lambda *_a: _data(hello="world", hash=SECRET))
    said = await _run(executor, "query_nodezero_graphql", query="query { hello }")
    assert "world" in said and SECRET not in said


async def test_no_tool_starts_a_test_without_approval(monkeypatch: pytest.MonkeyPatch) -> None:
    api, executor, definitions = _tools(monkeypatch, lambda *_a: _data())
    starting = {name: d for name, d in definitions.items() if d.starts_test}
    assert {"verify_nodezero_weaknesses"} < set(starting)
    for name, definition in starting.items():
        assert "nothing was started" in await _run(executor, name, **_arguments(definition)), name
    assert api.sent == []


def test_every_event_of_the_catalog_entry_is_one_the_catalog_can_serve() -> None:
    from app.api.v1.integration_catalog import PROVIDER_CATALOG
    from app.api.v1.schemas.integration import ProviderEvent

    catalog: dict[str, Any] = dict(PROVIDER_CATALOG)
    served = [ProviderEvent(**event) for event in catalog["horizon3"]["available_events"]]
    assert {e.event for e in served} == {tripwires.ALERT, tripwires.TEST, tripwires.UNLABELLED}
    regions = [option["value"] for option in catalog["horizon3"]["extra_field_options"]["region"]]
    assert regions == list(_common.GATEWAYS) and regions[0] == _common.DEFAULT_REGION


# ── the tripwire webhook ────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("body", "event"),
    [
        ({"data": {"trip": {"is_test": False}}}, tripwires.ALERT),
        ({"data": {"trip": {"is_test": True}}}, tripwires.TEST),
        ({"trips": [{"is_test": False}, {"is_test": True}]}, tripwires.TEST),
        ({"type": "tripwire"}, tripwires.UNLABELLED),
        ({"is_test": "false"}, tripwires.UNLABELLED),
    ],
)
def test_a_tripwire_event_is_real_only_when_it_says_so(body: dict[str, Any], event: str) -> None:
    request = _request({tripwires.TOKEN_HEADER: "s"})
    assert webhooks._extract_event_key(request, body) == event
    assert webhooks._generic_webhook_event_key(body, request) == event


def _request(headers: dict[str, str]) -> Request:
    raw = [(k.lower().encode(), v.encode()) for k, v in headers.items()]
    return Request({"type": "http", "method": "POST", "path": "/", "query_string": b"", "headers": raw})


def test_a_tripwire_delivery_needs_the_secret_and_never_stores_it() -> None:
    webhooks._verify_signature(b"{}", SECRET, _request({tripwires.TOKEN_HEADER: SECRET}))
    with pytest.raises(HTTPException) as refused:
        webhooks._verify_signature(b"{}", SECRET, _request({tripwires.TOKEN_HEADER: "other"}))
    assert refused.value.status_code == 401
    kept = webhooks._safe_webhook_headers(_request({tripwires.TOKEN_HEADER: SECRET, "X-Kept": "1"}))
    assert kept == {"x-kept": "1"}
