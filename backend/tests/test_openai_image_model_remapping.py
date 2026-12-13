"""OpenAI image models: the retired DALL-E ids are refused, never remapped (#5257).

Covers:
- ``dall-e-3`` / ``dall-e-2`` are refused by ``generate_image`` with no SDK
  call, and the remap helpers (``canonical_image_model``, the size map, the
  ``response_format`` gate) are gone.
- A GPT image model is sent as is, without ``response_format``.
- ``list_image_models()`` offers only ``gpt-image-*`` models and falls back to
  the default when the live answer lists none.
"""

import base64
from collections.abc import Iterator
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from app.llm.openai_provider import OpenAIProvider


def _make_provider() -> OpenAIProvider:
    return OpenAIProvider(api_key="test-key")


def _fake_image_response() -> SimpleNamespace:
    """A minimal SDK-shaped response carrying a few bytes (not a real PNG)."""
    raw_bytes = b"\x89PNG\r\n\x1a\n" + b"\x00" * 8
    b64_payload = base64.b64encode(raw_bytes).decode()
    return SimpleNamespace(data=[SimpleNamespace(b64_json=b64_payload)])


@pytest.fixture
def image_provider_with_mock_generate() -> Iterator[tuple[OpenAIProvider, AsyncMock]]:
    """Yield a provider plus the mock that intercepts ``images.generate``."""
    provider = _make_provider()
    with patch.object(provider.client.images, "generate", new_callable=AsyncMock) as mock_generate:
        mock_generate.return_value = _fake_image_response()
        yield provider, mock_generate


def _called_kwargs(mock_generate: AsyncMock) -> dict:
    return dict(mock_generate.call_args.kwargs)


# ---------------------------------------------------------------------------
# Retired DALL-E ids are refused
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("model", ["dall-e-3", "dall-e-2"])
async def test_generate_image_refuses_a_retired_dall_e_model(
    image_provider_with_mock_generate: tuple[OpenAIProvider, AsyncMock], model: str
) -> None:
    provider, mock_generate = image_provider_with_mock_generate
    with pytest.raises(ValueError, match="retired"):
        await provider.generate_image("a cat", model=model)
    mock_generate.assert_not_called()


def test_the_remap_helpers_are_gone() -> None:
    for name in (
        "canonical_image_model",
        "_DEPRECATED_IMAGE_MODELS",
        "_logged_deprecated_models",
        "_DALL_E_TO_GPT_IMAGE_1_SIZE_MAP",
        "_RESPONSE_FORMAT_SUPPORTED_PREFIXES",
    ):
        assert not hasattr(OpenAIProvider, name), name


# ---------------------------------------------------------------------------
# GPT image models are sent as is
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_generate_image_passes_through_current_model_unchanged(
    image_provider_with_mock_generate: tuple[OpenAIProvider, AsyncMock],
) -> None:
    provider, mock_generate = image_provider_with_mock_generate
    await provider.generate_image("a bird", model="gpt-image-1", size="1536x1024")
    kwargs = _called_kwargs(mock_generate)
    assert kwargs["model"] == "gpt-image-1"
    assert kwargs["size"] == "1536x1024"
    assert kwargs["prompt"] == "a bird"
    assert "response_format" not in kwargs


@pytest.mark.asyncio
async def test_generate_image_defaults_to_gpt_image_1_when_no_model_given(
    image_provider_with_mock_generate: tuple[OpenAIProvider, AsyncMock],
) -> None:
    provider, mock_generate = image_provider_with_mock_generate
    await provider.generate_image("a fish")
    kwargs = _called_kwargs(mock_generate)
    assert kwargs["model"] == "gpt-image-1"
    assert "response_format" not in kwargs


# ---------------------------------------------------------------------------
# list_image_models — only GPT image models
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_list_image_models_fallback_excludes_dall_e_3():
    """When the OpenAI models API raises, the fallback must not include
    dall-e-3 since that model no longer exists on the OpenAI API."""
    provider = _make_provider()

    with patch.object(
        provider.client.models,
        "list",
        new_callable=AsyncMock,
        side_effect=Exception("network error"),
    ):
        models = await provider.list_image_models()

    assert "dall-e-3" not in models
    assert "gpt-image-1" in models


@pytest.mark.asyncio
async def test_list_image_models_filters_deprecated_from_live_response():
    """Deprecated IDs returned by the live OpenAI ``models`` endpoint must
    be stripped so the admin UI never offers a model that ``generate_image``
    would have to silently remap."""
    provider = _make_provider()

    fake_models = [
        SimpleNamespace(id="gpt-4o"),
        SimpleNamespace(id="gpt-image-1"),
        SimpleNamespace(id="dall-e-3"),
        SimpleNamespace(id="dall-e-2"),
        SimpleNamespace(id="whisper-1"),
    ]
    fake_list_response = SimpleNamespace(data=fake_models)

    with patch.object(
        provider.client.models,
        "list",
        new_callable=AsyncMock,
        return_value=fake_list_response,
    ):
        models = await provider.list_image_models()

    # Non-image models are filtered by prefix.
    assert "gpt-4o" not in models
    assert "whisper-1" not in models
    # Retired DALL-E ids are never offered.
    assert "dall-e-3" not in models
    assert "dall-e-2" not in models
    # Current image model is kept.
    assert "gpt-image-1" in models
    # Sorted reverse for UI consistency.
    assert models == sorted(models, reverse=True)


@pytest.mark.asyncio
async def test_list_image_models_falls_back_when_live_response_yields_no_image_models():
    """If the live ``/models`` response contains only chat / embedding /
    audio models — or only deprecated image IDs — the filter would
    otherwise yield ``[]`` and settings validation would incorrectly
    reject a reachable OpenAI provider as image-unsupported. The fallback
    must return the default image model so ``generate_image`` can still
    serve requests."""
    provider = _make_provider()

    fake_models = [
        SimpleNamespace(id="gpt-4o"),
        SimpleNamespace(id="dall-e-3"),  # filtered as deprecated
        SimpleNamespace(id="dall-e-2"),  # filtered as deprecated
        SimpleNamespace(id="whisper-1"),
    ]
    fake_list_response = SimpleNamespace(data=fake_models)

    with patch.object(
        provider.client.models,
        "list",
        new_callable=AsyncMock,
        return_value=fake_list_response,
    ):
        models = await provider.list_image_models()

    assert models == ["gpt-image-1"]


@pytest.mark.asyncio
async def test_list_image_models_falls_back_when_live_response_has_no_image_prefix_match():
    """Same fallback when the response contains zero image-prefix entries
    at all (not even deprecated ones)."""
    provider = _make_provider()

    fake_list_response = SimpleNamespace(
        data=[SimpleNamespace(id="gpt-4o"), SimpleNamespace(id="whisper-1")]
    )

    with patch.object(
        provider.client.models,
        "list",
        new_callable=AsyncMock,
        return_value=fake_list_response,
    ):
        models = await provider.list_image_models()

    assert models == ["gpt-image-1"]
