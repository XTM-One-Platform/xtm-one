# SPDX-License-Identifier: Apache-2.0

"""Schemas of the MeraGPT console (``api/v1/meragpt.py``).

The answers carry what ``integrations/providers/meragpt.py`` normalized: every
field typed on the way in.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

from app.api.v1.schemas.integration_llm_feed import FeedStatus


class ConsoleError(BaseModel):
    code: str
    message: str


class OverviewResponse(FeedStatus):
    """The API key's state, and the platform MeraGPT LLM provider this integration feeds."""

    has_api_key: bool
    #: MeraGPT knows the key; ``None`` when there is none or the check could not tell.
    key_valid: bool | None = None
    key_error: ConsoleError | None = None


class Model(BaseModel):
    id: str
    name: str | None = None
    description: str | None = None
    status: str | None = None
    available: bool = True
    context_window: int | None = None
    max_output_tokens: int | None = None
    input_per_million: float | None = None
    output_per_million: float | None = None
    task_endpoint: str | None = None
    #: ``decision``: served on System One (``/v1/systemone``), no chat form.
    kind: Literal["chat", "decision"] = "chat"
    release_date: str | None = None


class ModelsResponse(BaseModel):
    models: list[Model]


class RequestBlock(BaseModel):
    index: int | None = None
    words: int | None = None
    status: str | None = None
    reason: str | None = None


class RequestDetail(BaseModel):
    id: str
    model: str | None = None
    status: str | None = None
    latency_ms: float | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    cost_usd: float | None = None
    rewritten: int | None = None
    total: int | None = None
    blocks: list[RequestBlock] = Field(default_factory=list)
