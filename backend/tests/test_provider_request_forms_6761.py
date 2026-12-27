# SPDX-License-Identifier: Apache-2.0

"""What a request keeps per provider and per model, over the platform's own price catalog (#6761).

Which files a provider takes as they are, which wire form a relayed request
takes, and what the gateway reads from the provider that serves a model: each
table below is the rule the generic modules held by vendor name before the
adapters declared it, so a provider that loses a declaration fails here.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from fastapi import FastAPI

from app.agents.seed import _resolve_llm_model
from app.api.v1 import llm_proxy, llm_proxy_messages
from app.llm import file_resolver, openai_compat, router, transcription
from app.llm.anthropic_provider import _wire_tools
from app.llm.base import FileRef
from app.llm.gateway_provider import FiligranGatewayProvider
from app.llm.gemini_provider import GeminiProvider, gemini_wire_tools
from app.llm.litellm_provider import LiteLLMProvider
from app.llm.model_capabilities import takes_file_input
from app.llm.model_limits import _normalize_family_key
from app.llm.openai_compat import OpenAICompatibleProvider, openai_function_tools
from app.services import web_search
from app.tools.base import ToolDefinition

_PRICES = Path(router.__file__).parents[1] / "data" / "model_prices.json"
_MB = 1024 * 1024
_IMAGES_AND_PDF = {"image/png", "image/webp", "application/pdf"}
_OFFICE = {
    "text/csv",
    "text/plain",
    "text/markdown",
    "text/html",
    "application/msword",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "application/vnd.ms-excel",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
}
_ASKED = [*sorted(_IMAGES_AND_PDF | _OFFICE), "application/json", "audio/mpeg", "application/zip"]

#: File key -> (types sent as they are, PDF pages, PDF bytes, an uncounted PDF goes as text).
_FILES: dict[str, tuple[set[str], int | None, int | None, bool]] = {
    "anthropic": (_IMAGES_AND_PDF, 600, 20 * _MB, False),
    "gemini": (_IMAGES_AND_PDF, 1000, 12 * _MB, False),
    "openai": (_IMAGES_AND_PDF, 100, 32 * _MB, True),
    "bedrock": (_IMAGES_AND_PDF | _OFFICE, 600, None, False),
    "openai_compat": ({"image/png", "image/webp"}, None, None, False),
}

_UPSTREAMS: tuple[str | None, ...] = (None, "somebody-else", "google", *router.PROVIDER_MAP)


def _models() -> list[str]:
    """Every model id the shipped price catalog names, and the ids other routes give them."""
    found: set[str] = set()

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            for key, value in node.items():
                if key in {"model", "model_name", "model_pattern", "id"} and isinstance(value, str):
                    found.add(value)
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)

    walk(json.loads(_PRICES.read_text(encoding="utf-8")))
    named = {
        "claude-sonnet-5",
        "us.anthropic.claude-opus-5",
        "anthropic/claude-sonnet-5",
        "gemini-3.8-flash",
        "google/gemini-3.8-flash",
        "gpt-5.1",
        "o3-mini",
        "gpt-3.5-turbo",
        "mistral-medium-3.5",
        "default",
    }
    return sorted(found | named)


MODELS = _models()


def _family(model: str) -> str | None:
    key = _normalize_family_key(model)
    return "anthropic" if key.startswith("claude-") else "gemini" if key.startswith("gemini-") else None


def _gateway(target: str | None) -> FiligranGatewayProvider:
    provider = object.__new__(FiligranGatewayProvider)
    provider._target = target
    provider._owner_cache = {}
    provider._image_edit_masks = dict.fromkeys(MODELS)
    return provider


def _tool() -> ToolDefinition:
    return ToolDefinition(
        name="save",
        description="Saves.",
        input_schema={
            "type": "object",
            "properties": {"kind": {"type": ["string", "null"], "enum": ["a", ""]}},
            "anyOf": [{"required": ["kind"]}],
        },
    )


def _wire(tools: list[ToolDefinition], upstream: str | None) -> list[tuple[str, str, dict[str, Any] | None]]:
    if upstream == "anthropic":
        return [(w["name"], w["description"], w["input_schema"]) for w in _wire_tools(tools) or []]
    if upstream == "gemini":
        return gemini_wire_tools(tools)
    return [(t.name, t.description, t.input_schema) for t in tools]


def test_the_catalog_names_models_of_every_family() -> None:
    assert len(MODELS) > 40
    assert {_family(m) for m in MODELS} == {"anthropic", "gemini", None}


@pytest.mark.parametrize("key", sorted(_FILES))
async def test_the_files_each_provider_takes_as_they_are(key: str, monkeypatch: pytest.MonkeyPatch) -> None:
    async def one_page(*_args: Any) -> int:
        return 1

    monkeypatch.setattr(file_resolver, "_count_pdf_pages", one_page)

    async def text(file_ref: FileRef, **_kwargs: Any) -> file_resolver.FallbackText:
        return file_resolver.FallbackText(text="", filename=file_ref.filename)

    monkeypatch.setattr(file_resolver, "_extract_fallback", text)
    native = {
        kind
        for kind in _ASKED
        if isinstance(
            await file_resolver.resolve_file(FileRef.from_bytes(b"x", "f", kind), key), file_resolver.NativeFile
        )
    }
    assert native == _FILES[key][0]


@pytest.mark.parametrize("key", sorted(_FILES))
def test_the_pdf_limits_of_each_provider(key: str) -> None:
    _, pages, size, uncounted_as_text = _FILES[key]
    pdf = FileRef.from_bytes(b"x", "f.pdf", "application/pdf")

    def over(count: int | None, weight: int = 0) -> bool:
        return file_resolver._pdf_over_native_limits(pdf, count, key, weight)

    assert over(None) is uncounted_as_text
    assert (over(pages), over(pages + 1)) == (False, True) if pages else not over(10**6)
    assert (over(1, size), over(1, size + 1)) == (False, True) if size else not over(1, 10**12)


def test_a_model_that_refuses_file_input_takes_images_only() -> None:
    for model in MODELS:
        expected = "openai" if takes_file_input(model) else "openai_compat"
        assert file_resolver.native_file_key("openai", model) == expected, model


@pytest.mark.parametrize("upstream", _UPSTREAMS)
def test_the_tools_of_a_relayed_request_take_the_form_of_the_provider_that_serves_it(upstream: str | None) -> None:
    """Without a named upstream only a Claude name says the form: any server of the format passes its schema on."""
    forms = {
        name: openai_function_tools([_tool()], None, upstream=name) for name in (None, "anthropic", "gemini", "openai")
    }
    assert len({json.dumps(form) for form in forms.values()}) == 3
    for model in MODELS:
        served = upstream or ("anthropic" if _family(model) == "anthropic" else None)
        sent = openai_function_tools([_tool()], model, upstream=upstream) or []
        assert [
            (t["function"]["name"], t["function"]["description"], t["function"].get("parameters")) for t in sent
        ] == _wire([_tool()], served), (model, upstream)


async def test_any_server_of_the_format_is_known_to_serve_claude_by_name_alone() -> None:
    provider = object.__new__(OpenAICompatibleProvider)
    for model in MODELS:
        assert await provider._upstream_of(model) == ("anthropic" if _family(model) == "anthropic" else None), model
        assert await provider._file_provider_key(model) == "openai_compat"


@pytest.mark.parametrize("target", _UPSTREAMS[1:])
async def test_what_the_gateway_reads_from_the_provider_behind_a_model(target: str) -> None:
    gateway = _gateway(target)
    for model in MODELS:
        served = _family(model) or target
        assert await gateway._upstream_of(model) == served, model
        native = target in {"anthropic", "gemini", "openai"} and takes_file_input(model)
        assert await gateway._file_provider_key(model) == (target if native else "openai_compat"), model
        assert gateway.image_takes_mask(model) is ("gemini" not in (_family(model), target)), model


@pytest.mark.parametrize("target", _UPSTREAMS[1:])
async def test_the_proxy_streams_a_document_tool_only_to_the_provider_that_takes_the_flag(
    target: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    marked = [{"marked": True}]
    monkeypatch.setattr(llm_proxy, "stream_document_tool_inputs", lambda *_args: marked)
    gateway = _gateway(target)
    for model in ("claude-sonnet-5", "gemini-3.8-flash", "gpt-5.1", "default"):
        sent = await llm_proxy._pass_through_tools(gateway, model, [{}])
        assert (sent == marked) is ((_family(model) or target) == "anthropic"), model


@pytest.mark.parametrize("target", _UPSTREAMS[1:])
async def test_the_gateway_speaks_the_prebuilt_voices_of_one_provider_alone(
    target: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def none(*_args: Any) -> list[Any]:
        return []

    monkeypatch.setattr(OpenAICompatibleProvider, "list_voices", none)
    monkeypatch.setattr(FiligranGatewayProvider, "_elevenlabs_speaks", lambda *_args: False)
    voices = await _gateway(target).list_voices("house-voice")
    assert voices == (GeminiProvider.prebuilt_voices() if target == "gemini" else [])


def test_the_messages_routes_keep_their_place_and_their_published_shape() -> None:
    app = FastAPI()
    for module in (llm_proxy, llm_proxy_messages):
        app.include_router(module.router, prefix="/v1", tags=["llm-proxy"])
    paths = app.openapi()["paths"]
    assert list(paths)[-2:] == ["/v1/messages", "/v1/messages/count_tokens"]
    answered = {"200": {"description": "Successful Response", "content": {"application/json": {"schema": {}}}}}
    for path, name in (("/v1/messages", "messages"), ("/v1/messages/count_tokens", "count_tokens")):
        [(method, operation)] = paths[path].items()
        assert method == "post"
        assert operation["tags"] == ["llm-proxy"]
        assert operation["operationId"] == f"proxy_anthropic_{name}{path.replace('/', '_')}_post"
        assert operation["responses"] == answered
        assert "requestBody" not in operation and "parameters" not in operation


def test_the_format_base_keeps_its_name() -> None:
    assert openai_compat.OpenAICompatibleProvider.provider_name == "openai_compat"


def test_a_seeded_model_is_kept_only_when_its_provider_is_configured() -> None:
    claude = {"llm_model": "claude-sonnet-5"}
    assert _resolve_llm_model(claude, model_providers=frozenset({"openai"})) is None
    assert _resolve_llm_model(claude, model_providers=frozenset({"anthropic"})) == "claude-sonnet-5"
    assert _resolve_llm_model({"llm_model": "seed-model"}, model_providers=frozenset()) == "seed-model"
    assert _resolve_llm_model({}, model_providers=frozenset()) is None


async def test_a_silent_litellm_proxy_offers_the_same_four_models() -> None:
    async def unreachable() -> None:
        raise ConnectionError

    provider = object.__new__(LiteLLMProvider)
    provider.client = SimpleNamespace(models=SimpleNamespace(list=unreachable))
    assert await provider.list_models() == ["gpt-6-astra", "gpt-4o", "claude-sonnet-5", "gemini-3.8-flash"]


def test_the_embedding_refusal_names_the_same_providers_in_the_same_order() -> None:
    named = [router.PROVIDER_MAP[name].display_name for name in router.EMBEDDING_DEFAULTS]
    assert ", ".join(named) == "OpenAI, Gemini, Azure OpenAI, Mistral, Bedrock, Ollama"


async def test_dictation_runs_on_an_openai_key_and_names_it(monkeypatch: pytest.MonkeyPatch) -> None:
    asked: list[Any] = []
    configs = [SimpleNamespace(id="c1", provider="openai", display_name="House")]

    async def usable(_db: Any, _user: Any, providers: Any) -> list[Any]:
        asked.append(tuple(providers))
        return configs

    async def reveal(*_args: Any) -> str:
        return "sk-test"

    monkeypatch.setattr("app.llm.provider_access.usable_provider_configs", usable)
    monkeypatch.setattr("app.services.vault.reveal_field", reveal)
    transcriber = await transcription.resolve_transcriber(None, None)
    assert asked == [("openai",)]
    assert (transcriber.api_key, transcriber.model, transcriber.provider) == ("sk-test", "whisper-1", "OpenAI (House)")
    configs[0].display_name = ""
    assert (await transcription.resolve_transcriber(None, None)).provider == "OpenAI"
    configs.clear()
    with pytest.raises(transcription.TranscriptionUnavailableError, match=r"^An OpenAI provider available to you"):
        await transcription.resolve_transcriber(None, None)


_SEARCHES = {
    "anthropic": (
        "https://api.anthropic.com/v1/messages",
        {"x-api-key": "k", "anthropic-version": "2023-06-01", "content-type": "application/json"},
        {
            "model": "claude-sonnet-5",
            "max_tokens": 2048,
            "messages": [{"role": "user", "content": "who"}],
            "tools": [{"type": "web_search_20250305", "name": "web_search", "max_uses": 5}],
        },
    ),
    "openai": (
        "https://api.openai.com/v1/responses",
        {"Authorization": "Bearer k", "content-type": "application/json"},
        {"model": "gpt-4o", "input": "who", "tools": [{"type": "web_search"}], "max_output_tokens": 2048},
    ),
}


@pytest.mark.parametrize("provider", sorted(_SEARCHES))
async def test_a_web_search_sends_each_provider_its_own_request(provider: str, monkeypatch: pytest.MonkeyPatch) -> None:
    sent: list[Any] = []

    async def post(
        _client: httpx.AsyncClient, url: str, *, headers: dict[str, str], json: dict[str, Any]
    ) -> httpx.Response:
        sent.append((url, headers, json))
        return httpx.Response(200, json={})

    monkeypatch.setattr(httpx.AsyncClient, "post", post)
    answer = await web_search.search(provider, " k ", " who ")
    assert sent == [_SEARCHES[provider]]
    assert (answer.provider, answer.text) == (provider, "")


async def test_a_provider_without_a_web_search_is_refused() -> None:
    with pytest.raises(web_search.SearchError, match=r"^'mistral' has no web search this code can read$"):
        await web_search.search("mistral", "k", "who")
