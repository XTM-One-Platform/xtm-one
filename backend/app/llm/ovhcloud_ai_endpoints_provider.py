# SPDX-License-Identifier: Apache-2.0

"""OVHcloud AI Endpoints LLM provider - open models hosted by OVHcloud in Europe.

OVHcloud AI Endpoints (https://www.ovhcloud.com/en/public-cloud/ai-endpoints/)
serves open models (gpt-oss, Qwen, Mistral, Llama, DeepSeek, ...) behind one
OpenAI-compatible API, ``https://oai.endpoints.kepler.ai.cloud.ovh.net/v1``:
chat completions with tools, streaming and structured output on the models
that support them, and embeddings (``/v1/embeddings``: ``bge-m3``,
``Qwen3-Embedding-8B``, ...). It is called with an AI Endpoints API key, a
bearer token created in a Public Cloud project.

``GET /v1/models`` lists every model with its context window
(``context_length``) and output cap (``max_completion_tokens``) but no type:
a model with an output cap writes text (chat), one with a window and no
output cap reads text only (embeddings), one with neither serves speech,
images or text-to-speech, which this provider does not offer
(:func:`model_kind`).

The provider is added in Settings with an API key, or fed by a
company-managed OVHcloud AI Endpoints integration
(``services/ovhcloud_ai_endpoints_llm_provider.py``).
"""

from __future__ import annotations

import logging
from typing import Any, Literal

import openai

from app.core.utils import format_exception_message
from app.llm.model_limits import reported_context_window
from app.llm.openai_compat import OpenAICompatibleProvider

logger = logging.getLogger(__name__)

PROVIDER = "ovhcloud_ai_endpoints"
API_HOST = "https://oai.endpoints.kepler.ai.cloud.ovh.net"
BASE_URL = f"{API_HOST}/v1"

ModelKind = Literal["chat", "embedding", "other"]


def model_kind(context_length: int | None, max_completion_tokens: int | None) -> ModelKind:
    """What a model is served as, read from the shape of its ``/v1/models`` entry.

    The listing names no type: a model that writes text (an output cap) is a
    chat model, one that reads text and writes none an embedding model, one
    with no text window (speech, image, text-to-speech) something else.
    """
    if max_completion_tokens:
        return "chat"
    if context_length:
        return "embedding"
    return "other"


def _kind(entry: dict[str, Any]) -> ModelKind:
    return model_kind(
        reported_context_window(entry.get("context_length")),
        reported_context_window(entry.get("max_completion_tokens")),
    )


class OVHcloudAIEndpointsProvider(OpenAICompatibleProvider):
    """OVHcloud AI Endpoints - open models on OVHcloud's OpenAI-compatible API."""

    provider_name = PROVIDER
    base_url = BASE_URL
    default_model = "gpt-oss-120b"
    # The listing's windows (32k to 1M) win per model through the config; this
    # floor stands for a model the listing does not size.
    context_window = 131_072
    max_output_tokens = 16_384

    async def _entries_of_kind(self, kind: ModelKind) -> list[str]:
        return sorted(
            entry["id"]
            for entry in await self._list_model_entries()
            if isinstance(entry.get("id"), str) and entry["id"] and _kind(entry) == kind
        )

    async def list_models(self) -> list[str]:
        """The models that write text: the chat models."""
        return await self._entries_of_kind("chat")

    async def list_embedding_models(self) -> list[str]:
        """The models that read text and write none: the embedding models."""
        try:
            return await self._entries_of_kind("embedding")
        except (openai.AuthenticationError, openai.PermissionDeniedError):
            raise
        except openai.APIError as exc:
            logger.warning("OVHcloud AI Endpoints embedding model listing failed: %s", format_exception_message(exc))
            return []

    async def embed(self, text: str, model: str | None = None) -> list[float]:
        """An embedding from ``/v1/embeddings``; the model is chosen in Settings (no default)."""
        if not model:
            raise ValueError("OVHcloud AI Endpoints embeddings need an embedding model chosen in Settings.")
        response = await self.client.embeddings.create(input=text, model=model)
        embedding: list[float] = response.data[0].embedding
        return embedding
