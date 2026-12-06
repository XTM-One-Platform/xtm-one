"""The OVHcloud AI Endpoints integration: its client, read tool, console routes, Test Connection and LLM provider.

Every answer is typed on the way in, every failure is an
``OVHcloudAIEndpointsError`` whose public message is a fixed sentence, the key
is checked without spending anything, a model's kind is read from the shape of
its listing entry, and the tool the shipped dashboard reads never changes
anything. The transport is an ``httpx.MockTransport``: nothing leaves the
process.
"""

from __future__ import annotations

import json
from types import SimpleNamespace

import httpx
import pytest
from fastapi.routing import APIRoute

from app.api.deps import require_ai_enabled
from app.api.v1 import integration_testing
from app.api.v1 import ovhcloud_ai_endpoints as console
from app.integrations.providers import ovhcloud_ai_endpoints as client
from app.llm.ovhcloud_ai_endpoints_provider import OVHcloudAIEndpointsProvider
from app.llm.router import PROVIDER_MAP
from app.services.tool_classification import classify_tool_name
from app.tools.base import CallableToolExecutor

_KEY = "ovh-ai-endpoints-test-key"


def _entry(model_id: str, owned_by: str, context: int, output: int, prompt: str, completion: str) -> dict:
    return {
        "id": model_id,
        "created": 1756386145,
        "object": "model",
        "owned_by": owned_by,
        "pricing": {
            "currency_unit": "USD",
            "completion": completion,
            "image": "0",
            "prompt": prompt,
            "request": "0",
            "input_cache_reads": "0",
            "input_cache_writes": "0",
        },
        "context_length": context,
        "max_completion_tokens": output,
    }


#: ``GET /v1/models`` as OVHcloud answered it (2026-12-04), trimmed to one model per kind.
_CATALOG = {
    "object": "list",
    "data": [
        _entry("gpt-oss-120b", "OpenAI", 131072, 131072, "0.00000009", "0.00000047"),
        _entry("bge-m3", "BAAI", 8192, 0, "0.00000001", "0"),
        _entry("whisper-large-v3", "OpenAi", 0, 0, "0", "0"),
        _entry("Meta-Llama-3_3-70B-Instruct", "meta-llama", 131072, 131072, "0.00000074", "0.00000074"),
        {"id": "../etc", "context_length": 1, "max_completion_tokens": 1},
        "not an entry",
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


async def test_the_catalog_is_typed_and_each_kind_read_from_its_shape(monkeypatch):
    seen = _install(monkeypatch, lambda r: _json(200, _CATALOG))
    models = await client.list_models(_KEY)

    assert str(seen[0].url) == "https://oai.endpoints.kepler.ai.cloud.ovh.net/v1/models"
    assert seen[0].headers["authorization"] == f"Bearer {_KEY}"
    assert [m["id"] for m in models] == ["bge-m3", "gpt-oss-120b", "Meta-Llama-3_3-70B-Instruct", "whisper-large-v3"]
    by_id = {m["id"]: m for m in models}
    assert by_id["gpt-oss-120b"] == {
        "id": "gpt-oss-120b",
        "owned_by": "OpenAI",
        "kind": "chat",
        "context_window": 131072,
        "max_output_tokens": 131072,
        "input_per_million": pytest.approx(0.09),
        "output_per_million": pytest.approx(0.47),
        "created": "2025-08-28",
    }
    assert by_id["bge-m3"]["kind"] == "embedding" and by_id["bge-m3"]["output_per_million"] is None
    assert by_id["bge-m3"]["input_per_million"] == pytest.approx(0.01)
    assert by_id["whisper-large-v3"]["kind"] == "other" and by_id["whisper-large-v3"]["context_window"] is None


async def test_the_catalog_is_read_anonymously_without_a_key(monkeypatch):
    seen = _install(monkeypatch, lambda r: _json(200, _CATALOG))
    await client.list_models()
    assert "authorization" not in seen[0].headers


async def test_the_catalog_is_read_once_per_few_minutes(monkeypatch):
    seen = _install(monkeypatch, lambda r: _json(200, _CATALOG))
    await client.list_models(_KEY)
    await client.list_models(_KEY)
    assert len(seen) == 1


def test_the_catalog_summary_fits_the_dashboard_shapes():
    summary = client.catalog_summary(client.normalize_catalog(_CATALOG))
    assert summary["total_models"] == 4
    assert summary["chat_models"] == 2 and summary["embedding_models"] == 1
    assert summary["lowest_input_per_million"] == pytest.approx(0.09)
    assert summary["largest_context_window"] == 131072
    # Speech and image models have no text window: kept out of the text distributions.
    assert [i["label"] for i in summary["context_windows"]["items"]] == [
        "bge-m3",
        "gpt-oss-120b",
        "Meta-Llama-3_3-70B-Instruct",
    ]
    assert summary["kinds"]["items"] == [
        {"label": "Chat", "value": 2},
        {"label": "Embedding", "value": 1},
        {"label": "Speech, image or other", "value": 1},
    ]
    assert {i["label"] for i in summary["vendors"]["items"]} == {"OpenAI", "BAAI", "OpenAi", "meta-llama"}
    assert {c["key"] for c in summary["columns"]} <= set(summary["rows"][0])


def test_a_listing_without_data_is_an_invalid_response():
    with pytest.raises(client.OVHcloudAIEndpointsError) as raised:
        client.normalize_catalog({"object": "list"})
    assert raised.value.kind == "invalid_response"


# ---------------------------------------------------------------------------
# The key
# ---------------------------------------------------------------------------


async def test_a_key_is_checked_on_the_listing_without_spending(monkeypatch):
    seen = _install(monkeypatch, lambda r: _json(200, _CATALOG))
    await client.check_key(_KEY)
    assert seen[0].method == "GET" and seen[0].url.path == "/v1/models"
    assert seen[0].headers["authorization"] == f"Bearer {_KEY}"


@pytest.mark.parametrize(
    ("status", "code", "kind"),
    [
        (401, "unauthorized", "auth"),
        # A revoked key answers 403 "Authentication Failed".
        (403, "forbidden", "auth"),
        (404, "unknown_url", "not_found"),
        (429, "rate_limited", "rate_limited"),
        (422, "invalid", "invalid_request"),
        (503, "unavailable", "unavailable"),
    ],
)
async def test_every_refusal_is_a_fixed_kind_and_sentence(monkeypatch, status, code, kind):
    _install(monkeypatch, lambda r: _error(status, code))
    with pytest.raises(client.OVHcloudAIEndpointsError) as raised:
        await client.check_key(_KEY)
    assert raised.value.kind == kind
    assert "upstream says" not in raised.value.public_message


async def test_a_non_json_answer_is_an_invalid_response(monkeypatch):
    _install(
        monkeypatch, lambda r: httpx.Response(200, headers={"content-type": "text/html"}, stream=_Stream(b"<html>"))
    )
    with pytest.raises(client.OVHcloudAIEndpointsError) as raised:
        await client.check_key(_KEY)
    assert raised.value.kind == "invalid_response"


# ---------------------------------------------------------------------------
# Read tool
# ---------------------------------------------------------------------------


def test_the_tool_only_reads_and_classifies_as_a_read():
    definitions = client.build_tools(_KEY, CallableToolExecutor())
    assert [d.name for d in definitions] == ["ovhcloud_ai_endpoints_list_models"]
    assert definitions[0].read_only is True
    assert classify_tool_name(definitions[0].name)[0] == "read"


def test_no_key_no_tools():
    assert client.build_tools("  ", CallableToolExecutor()) == []


async def test_a_refused_tool_answers_an_error_the_dashboard_shows(monkeypatch):
    from app.tools.base import ToolCall

    _install(monkeypatch, lambda r: _error(503, "unavailable"))
    executor = CallableToolExecutor()
    client.build_tools(_KEY, executor)
    result = await executor.execute_tool(ToolCall(id="1", name="ovhcloud_ai_endpoints_list_models", arguments={}))
    assert result.is_error and "could not be reached" in result.content


# ---------------------------------------------------------------------------
# Test Connection
# ---------------------------------------------------------------------------


async def test_test_connection_checks_the_key(monkeypatch):
    seen: list[str] = []

    async def _check(api_key):
        seen.append(api_key)

    monkeypatch.setattr(client, "check_key", _check)
    result = await integration_testing.test_provider_connectivity(
        "ovhcloud_ai_endpoints", f" {_KEY} ", {}, "OVHcloud AI Endpoints"
    )
    assert result == {"status": "ok", "message": "OVHcloud AI Endpoints is connected (API key verified)"}
    assert seen == [_KEY]


async def test_test_connection_reports_a_refused_key(monkeypatch):
    async def _check(api_key):
        raise client._error("auth")

    monkeypatch.setattr(client, "check_key", _check)
    result = await integration_testing.test_provider_connectivity(
        "ovhcloud_ai_endpoints", _KEY, {}, "OVHcloud AI Endpoints"
    )
    assert result["status"] == "error" and "refused" in result["message"]


async def test_test_connection_needs_a_key():
    result = await integration_testing.test_provider_connectivity(
        "ovhcloud_ai_endpoints", "", {}, "OVHcloud AI Endpoints"
    )
    assert result == {"status": "error", "message": "Missing API key"}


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


def test_every_console_route_calls_ovhcloud_only_with_ai_on():
    routes = [r for r in console.router.routes if isinstance(r, APIRoute)]
    assert {r.path for r in routes} == {
        "/{integration_id}/ovhcloud-ai-endpoints/overview",
        "/{integration_id}/ovhcloud-ai-endpoints/models",
        "/{integration_id}/ovhcloud-ai-endpoints/llm-provider",
        "/{integration_id}/ovhcloud-ai-endpoints/llm-provider/{config_id}/models",
        "/{integration_id}/ovhcloud-ai-endpoints/llm-provider/{config_id}",
    }
    for route in routes:
        assert require_ai_enabled in _dependency_calls(route), route.path


@pytest.mark.parametrize(
    ("kind", "status"), [("auth", 424), ("not_found", 404), ("rate_limited", 429), ("unavailable", 424)]
)
def test_a_refusal_is_never_a_401_or_502(kind, status):
    assert console._upstream_failure(client._error(kind)).status_code == status


async def test_only_chat_models_are_offered_to_the_platform_provider(monkeypatch):
    """An embedding model writes no text: offered, it could become the provider's chat default."""
    integration = SimpleNamespace(id="i", provider="ovhcloud_ai_endpoints")

    async def _models(db, integration):
        return client.normalize_catalog(_CATALOG)

    monkeypatch.setattr(console, "_models", _models)
    catalog = await console._catalog(None, integration)()
    assert catalog == {
        "gpt-oss-120b": {"context_length": 131072},
        "Meta-Llama-3_3-70B-Instruct": {"context_length": 131072},
    }


# ---------------------------------------------------------------------------
# The LLM provider
# ---------------------------------------------------------------------------


def _provider(monkeypatch) -> OVHcloudAIEndpointsProvider:
    provider = OVHcloudAIEndpointsProvider(api_key=_KEY)

    async def _entries():
        return [dict(e) for e in _CATALOG["data"] if isinstance(e, dict) and e["id"] != "../etc"]

    monkeypatch.setattr(provider, "_list_model_entries", _entries)
    return provider


def test_the_provider_is_registered_on_the_openai_compatible_base():
    assert PROVIDER_MAP["ovhcloud_ai_endpoints"] is OVHcloudAIEndpointsProvider
    assert OVHcloudAIEndpointsProvider.base_url == client.BASE_URL == "https://oai.endpoints.kepler.ai.cloud.ovh.net/v1"
    assert OVHcloudAIEndpointsProvider.decisions_api is None


async def test_the_provider_lists_chat_and_embedding_models_apart(monkeypatch):
    provider = _provider(monkeypatch)
    assert await provider.list_models() == ["Meta-Llama-3_3-70B-Instruct", "gpt-oss-120b"]
    assert await provider.list_embedding_models() == ["bge-m3"]
    windows = await provider.list_model_context_windows()
    assert windows == {"gpt-oss-120b": 131072, "bge-m3": 8192, "Meta-Llama-3_3-70B-Instruct": 131072}


async def test_an_embedding_needs_a_model_chosen_in_settings():
    with pytest.raises(ValueError, match="embedding model"):
        await OVHcloudAIEndpointsProvider(api_key=_KEY).embed("hello")
