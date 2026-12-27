# SPDX-License-Identifier: Apache-2.0

"""What a model provider's class declares, and what the router reads from it (#6761).

The router names no provider: its model names, its default models and its
structured-output format are the class's. These tables are the ones the router
held by name before, so a provider that loses a declaration fails here.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest

from app.llm import router
from app.services import structured_output

_SCHEMA = {"type": "object", "properties": {"answer": {"type": "string"}}, "required": ["answer"]}


def test_every_provider_is_registered_under_its_own_name() -> None:
    assert all(name == cls.provider_name for name, cls in router.PROVIDER_MAP.items())
    assert len(router.PROVIDER_MAP) == 22


def test_the_embedding_defaults_and_the_order_they_are_tried_in() -> None:
    assert list(router.EMBEDDING_DEFAULTS.items()) == [
        ("openai", "text-embedding-3-large"),
        ("gemini", "text-embedding-004"),
        ("azure_openai", "text-embedding-3-large"),
        ("mistral", "mistral-embed"),
        ("bedrock", "amazon.titan-embed-text-v2:0"),
        ("ollama", "nomic-embed-text"),
    ]


def test_the_image_defaults_and_the_order_they_are_tried_in() -> None:
    assert list(router.IMAGE_DEFAULTS.items()) == [
        ("openai", "gpt-image-1"),
        ("gemini", "imagen-3.0-generate-002"),
    ]


@pytest.mark.parametrize(
    ("model", "provider"),
    [
        ("gpt-5.1", "openai"),
        ("o1-mini", "openai"),
        ("o3-pro", "openai"),
        ("o4-mini", "openai"),
        ("chatgpt-4o-latest", "openai"),
        ("claude-sonnet-5", "anthropic"),
        ("gemini-3.8-flash", "gemini"),
        ("mistral-large-latest", "mistral"),
        ("open-mistral-nemo", "mistral"),
        ("codestral-latest", "mistral"),
        ("pixtral-large-latest", "mistral"),
        ("grok-4.6", "xai"),
        ("anthropic/claude-sonnet-5", "openrouter"),
        ("openai/gpt-5.1", "openrouter"),
        ("google/gemini-3.8-flash", "openrouter"),
        ("meta-llama/llama-4", "openrouter"),
        ("mistralai/mistral-large", "openrouter"),
        ("x-ai/grok-4.6", "openrouter"),
        ("anthropic.claude-sonnet-5", "bedrock"),
        ("meta.llama4", "bedrock"),
        ("mistral.mistral-large", "bedrock"),
        ("amazon.nova-pro", "bedrock"),
        ("cohere.command-r", "bedrock"),
        ("llama3.2", None),
        ("my-deployment", None),
        ("", None),
    ],
)
def test_a_model_no_provider_lists_goes_to_the_one_whose_names_it_follows(model: str, provider: str | None) -> None:
    assert router._infer_provider_from_model(model) == provider


def test_no_two_providers_claim_one_model_name() -> None:
    """The answer never depends on the order the providers are registered in."""
    claims = [(prefix, name) for prefixes, name in router.MODEL_ID_PREFIXES for prefix in prefixes]
    clashes = [
        (prefix, name, other, owner)
        for prefix, name in claims
        for other, owner in claims
        if name != owner and prefix.startswith(other)
    ]
    assert clashes == []


def test_the_packages_a_provider_failure_is_told_by() -> None:
    """What ``kb_document_errors`` held by name before."""
    assert sorted(router.PROVIDER_ERROR_PACKAGES) == [
        "aiobotocore",
        "aiohttp",
        "anthropic",
        "botocore",
        "google",
        "httpcore",
        "httpx",
        "litellm",
        "mistralai",
        "openai",
    ]


@pytest.mark.parametrize("name", sorted(router.PROVIDER_MAP))
def test_a_provider_declares_the_package_of_every_error_type_it_names(name: str) -> None:
    cls = router.PROVIDER_MAP[name]
    named = {
        error.__module__.split(".")[0] for error in (*cls.transport_errors, *cls.timeout_errors, *cls.stream_errors)
    }
    assert named - {"app"} <= router.PROVIDER_ERROR_PACKAGES


def test_the_providers_validated_by_a_probe_for_embeddings() -> None:
    assert {name for name, cls in router.PROVIDER_MAP.items() if cls.embedding_validated_by_probe} == {
        "custom_openai",
        "litellm",
    }
    assert {name for name, cls in router.PROVIDER_MAP.items() if cls.embedding_dimensions_probed} == {"custom_openai"}


@pytest.mark.parametrize("name", sorted(set(router.PROVIDER_MAP) - router.CHATLESS_PROVIDERS))
def test_every_provider_that_chats_asks_for_a_schema_in_its_own_format(name: str) -> None:
    builders: dict[str, Callable[[dict[str, Any]], dict[str, Any]]] = {
        "anthropic": structured_output.build_anthropic_structured_output,
        "bedrock": structured_output.build_bedrock_structured_output,
        "gemini": structured_output.build_gemini_response_schema,
    }
    builder: Callable[[dict[str, Any]], dict[str, Any]] = builders.get(
        name, structured_output.build_openai_response_format
    )
    provider = object.__new__(router.PROVIDER_MAP[name])
    assert structured_output.build_native_structured_output(provider, _SCHEMA) == builder(_SCHEMA)
