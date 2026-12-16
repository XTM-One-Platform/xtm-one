"""The MeraGPT integration: its client, read tools, console routes, Test Connection and LLM provider.

Every answer is typed on the way in, every failure is a ``MeraGPTError`` whose
public message is a fixed sentence, a request id reaches a URL only once
checked, the key is checked without spending anything, and the tools the
shipped dashboard reads never change anything. The transport is an
``httpx.MockTransport``: nothing leaves the process.
"""

from __future__ import annotations

import json
from types import SimpleNamespace

import httpx
import pytest
from fastapi import HTTPException
from fastapi.routing import APIRoute

from app.api.deps import require_ai_enabled
from app.api.v1 import integration_testing
from app.api.v1 import meragpt as console
from app.integrations.providers import meragpt as client
from app.llm.decisions import DECISIONS_SYSTEM_ONE
from app.llm.meragpt_provider import MeraGPTProvider
from app.llm.router import PROVIDER_MAP
from app.services.tool_classification import classify_tool_name
from app.tools.base import CallableToolExecutor

_KEY = "mg-live-test"

#: ``GET /v1/models`` as MeraGPT answered it (2026-12-02), trimmed to two models.
_CATALOG = {
    "models": [
        {"name": "decider-1", "description": "Typed decisions.", "release_date": "2026-09-22"},
        {"name": "restyler-1", "description": "Rewrite text.", "release_date": "2026-09-02"},
    ],
    "object": "list",
    "data": [
        {
            "id": "decider-1",
            "object": "model",
            "created": 0,
            "owned_by": "meragpt",
            "meragpt": {
                "name": "Decider 1.1",
                "description": "Typed, calibrated decisions over any state, in one call.",
                "status": "available",
                "available": True,
                "context_window": 32768,
                "max_output_tokens": 0,
                "pricing": {"input_usd_per_million_tokens": 0.04, "output_usd_per_million_tokens": 0},
                "task_endpoint": "/v1/systemone",
            },
        },
        {
            "id": "restyler-1",
            "object": "model",
            "created": 0,
            "owned_by": "meragpt",
            "meragpt": {
                "name": "Restyler 1.1",
                "description": "Make AI-written text read like a person wrote it.",
                "status": "available",
                "available": True,
                "context_window": 4096,
                "max_output_tokens": 2048,
                "pricing": {"input_usd_per_million_tokens": 0.04, "output_usd_per_million_tokens": 0.16},
                "task_endpoint": "/v1/restyle",
            },
        },
        {"id": "../etc", "meragpt": {}},
    ],
}


class _Stream(httpx.AsyncByteStream):
    def __init__(self, body: bytes) -> None:
        self._body = body

    async def __aiter__(self):
        for start in range(0, len(self._body), 512):
            yield self._body[start : start + 512]


def _json(status: int, body) -> httpx.Response:
    return httpx.Response(
        status, headers={"content-type": "application/json"}, stream=_Stream(json.dumps(body).encode())
    )


def _error(status: int, code: str) -> httpx.Response:
    return _json(status, {"error": {"message": f"upstream says {code}", "type": "x", "param": None, "code": code}})


def _install(monkeypatch, handler) -> list[httpx.Request]:
    seen: list[httpx.Request] = []
    real = httpx.AsyncClient

    def _recording(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return handler(request)

    def _client(**kwargs):
        return real(transport=httpx.MockTransport(_recording), **kwargs)

    monkeypatch.setattr(client, "egress_client", _client)
    client.forget_catalog()
    return seen


# ---------------------------------------------------------------------------
# Catalog
# ---------------------------------------------------------------------------


async def test_the_catalog_is_public_typed_and_sorted_by_kind(monkeypatch):
    seen = _install(monkeypatch, lambda r: _json(200, _CATALOG))
    models = await client.list_models()

    assert str(seen[0].url) == "https://meragpt.com/v1/models"
    assert "authorization" not in seen[0].headers
    assert [m["id"] for m in models] == ["decider-1", "restyler-1"]
    decider, restyler = models
    assert decider["kind"] == "decision" and decider["max_output_tokens"] == 0
    assert decider["release_date"] == "2026-09-22"
    assert restyler == {
        "id": "restyler-1",
        "name": "Restyler 1.1",
        "description": "Make AI-written text read like a person wrote it.",
        "status": "available",
        "available": True,
        "context_window": 4096,
        "max_output_tokens": 2048,
        "input_per_million": 0.04,
        "output_per_million": 0.16,
        "task_endpoint": "/v1/restyle",
        "kind": "chat",
        "release_date": "2026-09-02",
    }


async def test_the_catalog_is_read_once_per_few_minutes(monkeypatch):
    seen = _install(monkeypatch, lambda r: _json(200, _CATALOG))
    await client.list_models()
    await client.list_models()
    assert len(seen) == 1


def test_the_catalog_summary_fits_the_dashboard_shapes():
    summary = client.catalog_summary(client.normalize_catalog(_CATALOG))
    assert summary["available_models"] == 2
    assert summary["decision_models"] == 1 and summary["chat_models"] == 1
    assert summary["lowest_input_per_million"] == 0.04
    assert summary["largest_context_window"] == 32768
    assert summary["context_windows"] == {
        "items": [{"label": "decider-1", "value": 32768}, {"label": "restyler-1", "value": 4096}]
    }
    assert {c["key"] for c in summary["columns"]} <= set(summary["rows"][0])


# ---------------------------------------------------------------------------
# Requests and the key
# ---------------------------------------------------------------------------


async def test_a_request_is_read_with_the_key_and_its_cost_typed(monkeypatch):
    body = {
        "id": "req_abc",
        "object": "request",
        "model": "restyler-1",
        "status": "succeeded",
        "latency_ms": 812,
        "usage": {"input_tokens": 188, "output_tokens": 40, "cost_usd": "$0.0000075"},
        "detail": {
            "rewritten": 1,
            "total": 2,
            "blocks": [{"index": 0, "words": 12, "status": "rewritten", "reason": None}],
        },
    }
    seen = _install(monkeypatch, lambda r: _json(200, body))
    detail = await client.get_request(_KEY, "req_abc")

    assert str(seen[0].url) == "https://meragpt.com/v1/requests/req_abc"
    assert seen[0].headers["authorization"] == f"Bearer {_KEY}"
    assert detail["cost_usd"] == pytest.approx(0.0000075)
    assert detail["input_tokens"] == 188 and detail["rewritten"] == 1
    assert detail["blocks"] == [{"index": 0, "words": 12, "status": "rewritten", "reason": None}]


@pytest.mark.parametrize("bad", ["../models", "a/b", "", "x" * 201, "id?x=1"])
async def test_a_request_id_never_reaches_a_url_unchecked(monkeypatch, bad):
    seen = _install(monkeypatch, lambda r: _json(200, {}))
    with pytest.raises(client.MeraGPTError) as raised:
        await client.get_request(_KEY, bad)
    assert raised.value.kind == "not_found"
    assert seen == []


async def test_a_known_key_is_checked_without_spending(monkeypatch):
    seen = _install(monkeypatch, lambda r: _error(404, "not_found"))
    await client.check_key(_KEY)
    assert seen[0].method == "GET" and seen[0].url.path.startswith("/v1/requests/")


@pytest.mark.parametrize(
    ("status", "code", "kind"),
    [
        (401, "invalid_api_key", "auth"),
        (402, "insufficient_credit", "insufficient_credit"),
        (403, "model_not_permitted", "forbidden"),
        (429, "capacity_saturated", "rate_limited"),
        (503, "no_capacity", "unavailable"),
    ],
)
async def test_every_refusal_is_a_fixed_kind_and_sentence(monkeypatch, status, code, kind):
    _install(monkeypatch, lambda r: _error(status, code))
    with pytest.raises(client.MeraGPTError) as raised:
        await client.check_key(_KEY)
    assert raised.value.kind == kind
    assert "upstream says" not in raised.value.public_message


# ---------------------------------------------------------------------------
# Read tools
# ---------------------------------------------------------------------------


def test_every_tool_only_reads_and_classifies_as_a_read():
    definitions = client.build_tools(_KEY, CallableToolExecutor())
    assert {d.name for d in definitions} == {"meragpt_list_models", "meragpt_get_usage_record"}
    for definition in definitions:
        assert definition.read_only is True
        assert classify_tool_name(definition.name)[0] == "read", definition.name


def test_no_key_no_tools():
    assert client.build_tools("  ", CallableToolExecutor()) == []


async def test_a_refused_tool_answers_an_error_the_dashboard_shows(monkeypatch):
    from app.tools.base import ToolCall

    _install(monkeypatch, lambda r: _error(503, "no_capacity"))
    executor = CallableToolExecutor()
    client.build_tools(_KEY, executor)
    result = await executor.execute_tool(ToolCall(id="1", name="meragpt_list_models", arguments={}))
    assert result.is_error and "could not be reached" in result.content


# ---------------------------------------------------------------------------
# Test Connection
# ---------------------------------------------------------------------------


async def test_test_connection_checks_the_key(monkeypatch):
    seen: list[str] = []

    async def _check(api_key):
        seen.append(api_key)

    monkeypatch.setattr(client, "check_key", _check)
    result = await integration_testing.test_provider_connectivity("meragpt", f" {_KEY} ", {}, "MeraGPT")
    assert result == {"status": "ok", "message": "MeraGPT is connected (API key verified)"}
    assert seen == [_KEY]


async def test_test_connection_reports_a_refused_key(monkeypatch):
    async def _check(api_key):
        raise client._error("auth")

    monkeypatch.setattr(client, "check_key", _check)
    result = await integration_testing.test_provider_connectivity("meragpt", _KEY, {}, "MeraGPT")
    assert result["status"] == "error" and "refused" in result["message"]


# ---------------------------------------------------------------------------
# Console routes
# ---------------------------------------------------------------------------


def _dependency_calls(route: APIRoute) -> set:
    calls, stack = set(), list(route.dependant.dependencies)
    while stack:
        dependency = stack.pop()
        calls.add(dependency.call)
        stack.extend(dependency.dependencies)
    return calls


def test_every_console_route_calls_meragpt_only_with_ai_on():
    routes = [r for r in console.router.routes if isinstance(r, APIRoute)]
    assert len(routes) == 6
    for route in routes:
        assert require_ai_enabled in _dependency_calls(route), route.path


async def test_a_bad_request_id_is_a_404_before_any_call(monkeypatch):
    integration = SimpleNamespace(id="i", provider="meragpt")

    async def _load(db, user, integration_id):
        return integration

    async def _never(*args, **kwargs):
        raise AssertionError("MeraGPT must not be called")

    monkeypatch.setattr(console, "_load", _load)
    monkeypatch.setattr(client, "get_request", _never)
    with pytest.raises(HTTPException) as raised:
        await console.get_request("i", "../x", user=SimpleNamespace(is_admin=True), db=None, _ai_gate=None)
    assert raised.value.status_code == 404


@pytest.mark.parametrize(
    ("kind", "status"), [("auth", 424), ("not_found", 404), ("rate_limited", 429), ("unavailable", 424)]
)
def test_a_refusal_is_never_a_401_or_502(kind, status):
    assert console._upstream_failure(client._error(kind)).status_code == status


# ---------------------------------------------------------------------------
# The LLM provider
# ---------------------------------------------------------------------------


def _provider(monkeypatch) -> MeraGPTProvider:
    provider = MeraGPTProvider(api_key=_KEY)

    async def _entries():
        return [dict(e) for e in _CATALOG["data"] if e["id"] != "../etc"]

    monkeypatch.setattr(provider, "_list_model_entries", _entries)
    return provider


def test_the_provider_is_registered_and_speaks_system_one():
    assert PROVIDER_MAP["meragpt"] is MeraGPTProvider
    assert MeraGPTProvider.base_url == "https://meragpt.com/v1"
    assert MeraGPTProvider.decisions_api == DECISIONS_SYSTEM_ONE


async def test_the_provider_lists_decision_models_apart_from_chat_ones(monkeypatch):
    provider = _provider(monkeypatch)
    assert await provider.list_models() == ["restyler-1"]
    assert await provider.list_decision_models() == ["decider-1"]
    assert await provider.list_model_context_windows() == {"decider-1": 32768, "restyler-1": 4096}
    assert await provider.decision_context_window("decider-1") == 32768


async def test_a_decision_model_is_never_offered_as_a_chat_model(monkeypatch):
    """It has no chat form: offered, it could become the provider's chat default."""
    integration = SimpleNamespace(id="i", provider="meragpt")

    async def _models(db, integration):
        return client.normalize_catalog(_CATALOG)

    monkeypatch.setattr(console, "_models", _models)
    catalog = await console._catalog(None, integration)()
    assert set(catalog) == {"restyler-1"}
