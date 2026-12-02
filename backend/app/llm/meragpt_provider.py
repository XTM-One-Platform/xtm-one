# SPDX-License-Identifier: Apache-2.0

"""MeraGPT LLM provider - small models that each do one job.

MeraGPT (https://meragpt.com) serves task models at ``https://meragpt.com/v1``
with an ``mg-live-...`` API key:

* **decision** models (``decider-1``) answer typed questions about a piece of
  state on TypeSafe's System One API (``POST /v1/systemone``), which the
  platform's decision models speak (``decisions_api``): a flow Classify node
  can run on them. They have no chat form;
* the others (``extractor-1``, ``restyler-1``, ``fanout-1``) also answer
  OpenAI-compatible chat completions, reading the last user message as their
  input: a text transformation, not a conversation, and no tool calls.

``GET /v1/models`` (public) says each model's task endpoint, context window,
output cap and prices under a ``meragpt`` block: the listings below sort the
models by it rather than by their names.

The provider is added in Settings with an API key, or fed by a company-managed
MeraGPT integration (``services/meragpt_llm_provider.py``).
"""

from __future__ import annotations

from typing import Any

from app.llm.decisions import DECISIONS_SYSTEM_ONE
from app.llm.model_limits import reported_context_window
from app.llm.openai_compat import OpenAICompatibleProvider

#: The task endpoint of the decision models, as the listing names it.
DECISION_ENDPOINT = "/v1/systemone"


def model_details(entry: dict[str, Any]) -> dict[str, Any]:
    """The ``meragpt`` block of a ``/models`` entry (empty when absent)."""
    details = entry.get("meragpt")
    return details if isinstance(details, dict) else {}


def is_available(entry: dict[str, Any]) -> bool:
    return model_details(entry).get("available") is not False


def is_decision_model(entry: dict[str, Any]) -> bool:
    """Served on the System One decisions API, with no chat form."""
    return model_details(entry).get("task_endpoint") == DECISION_ENDPOINT


class MeraGPTProvider(OpenAICompatibleProvider):
    """MeraGPT - task models, and decision models on System One."""

    provider_name = "meragpt"
    base_url = "https://meragpt.com/v1"
    default_model = "restyler-1"
    decisions_api = DECISIONS_SYSTEM_ONE
    lists_decision_models = True
    # The live listing's windows (4k to 32k) win per model through the
    # config; this floor stands for a model the listing does not size.
    context_window = 4_096
    max_output_tokens = 2_048

    async def _usable_entries(self) -> list[dict[str, Any]]:
        return [
            entry
            for entry in await self._list_model_entries()
            if isinstance(entry.get("id"), str) and entry["id"] and is_available(entry)
        ]

    async def list_models(self) -> list[str]:
        """The models with a chat form: every available model but the decision ones."""
        return sorted(e["id"] for e in await self._usable_entries() if not is_decision_model(e))

    async def list_decision_models(self) -> list[str]:
        """The models served on ``/v1/systemone``."""
        return sorted(e["id"] for e in await self._usable_entries() if is_decision_model(e))

    async def list_model_context_windows(self) -> dict[str, int] | None:
        """``meragpt.context_window`` of each model."""
        windows: dict[str, int] = {}
        for entry in await self._usable_entries():
            if tokens := reported_context_window(model_details(entry).get("context_window")):
                windows[entry["id"]] = tokens
        return windows

    async def decision_context_window(self, model: str) -> int | None:
        """The administrator's window for ``model``, else the one the listing reports."""
        if configured := (self.context_windows or {}).get(model):
            return configured
        return (await self.list_model_context_windows() or {}).get(model)
