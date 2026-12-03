# SPDX-License-Identifier: Apache-2.0

"""Abliteration LLM provider - the models of an Abliteration project.

Abliteration (https://abliteration.ai) serves its models behind an
OpenAI-compatible API (``https://api.abliteration.ai/v1``: chat completions
with tools, streaming and structured output, ``/models``), called with a
**Project API key** (``ak_...``). The organization's Admin API key is refused
for inference: it is the integration's, for its console.

The provider is added in Settings with a Project API key, or fed by a
company-managed Abliteration integration, which copies its Project API key in
and keeps it in step (``services/abliteration_llm_provider.py``). The models
offered are picked from the project's catalog, which says which ones the key
may use; there is no built-in model list to fall back on.
"""

from __future__ import annotations

from typing import Any

from app.llm.openai_compat import OpenAICompatibleProvider


def _usable(entry: dict[str, Any]) -> bool:
    """A model the key's project may call now: unlocked, and serving text."""
    access = entry.get("access")
    if isinstance(access, dict) and (access.get("available") is False or access.get("locked") is True):
        return False
    outputs = entry.get("output_modalities")
    return not isinstance(outputs, list) or not outputs or "text" in outputs


class AbliterationProvider(OpenAICompatibleProvider):
    """Abliteration - an organization's project, on its Project API key."""

    provider_name = "abliteration"
    base_url = "https://api.abliteration.ai/v1"
    # The catalog depends on the project: the model is always one the config
    # lists (picked from that catalog), never a built-in name that may not exist.
    default_model = None  # type: ignore[assignment]
    # A floor for a model whose window the listing does not report: the
    # config's per-model windows (the listing's ``context_length``) win.
    context_window = 128_000
    max_output_tokens = 16_384

    async def list_models(self) -> list[str]:
        """The models the Project API key's project may use now."""
        return sorted(
            entry["id"]
            for entry in await self._list_model_entries()
            if isinstance(entry.get("id"), str) and entry["id"] and _usable(entry)
        )
