# SPDX-License-Identifier: Apache-2.0

"""Schemas of the OVHcloud AI Endpoints console (``api/v1/ovhcloud_ai_endpoints.py``).

The answers carry what ``integrations/providers/ovhcloud_ai_endpoints.py``
normalized: every field typed on the way in.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel

from app.api.v1.schemas.integration_llm_feed import FeedStatus


class ConsoleError(BaseModel):
    code: str
    message: str


class OverviewResponse(FeedStatus):
    """The API key's state, and the platform OVHcloud AI Endpoints LLM provider this integration feeds."""

    has_api_key: bool
    #: OVHcloud accepts the key; ``None`` when there is none or the check could not tell.
    key_valid: bool | None = None
    key_error: ConsoleError | None = None


class Model(BaseModel):
    id: str
    owned_by: str | None = None
    #: Read from the listing's shape: ``chat`` writes text, ``embedding`` reads
    #: text only, ``other`` serves speech, images or text-to-speech.
    kind: Literal["chat", "embedding", "other"] = "chat"
    context_window: int | None = None
    max_output_tokens: int | None = None
    input_per_million: float | None = None
    output_per_million: float | None = None
    #: When OVHcloud added the model (``YYYY-MM-DD``).
    created: str | None = None


class ModelsResponse(BaseModel):
    models: list[Model]
