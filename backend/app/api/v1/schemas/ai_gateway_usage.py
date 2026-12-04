# SPDX-License-Identifier: Apache-2.0

"""Response models of the AI Gateway usage pages (``api/v1/ai_gateway_usage.py``)."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel

#: Whose calls a usage page sums: the reader's own, or the whole platform's.
UsageScope = Literal["me", "platform"]


class OverviewResponse(BaseModel):
    gateway_url: str
    #: ``platform_identity``: this platform's signed JWT; ``api_token``: the token set here.
    auth: Literal["platform_identity", "api_token"]
    #: The gateway sees each person apart (only with the platform's identity).
    per_person: bool
    #: The reader may open the platform-wide usage.
    can_read_platform: bool


class Usage(BaseModel):
    requests: int
    errors: int
    input_tokens: int
    output_tokens: int
    cached_input_tokens: int
    cache_write_input_tokens: int
    #: Null when the gateway has no pricing configured.
    cost_usd: float | None = None


class DayUsage(Usage):
    day: str


class ModelUsage(Usage):
    provider: str | None = None
    model: str | None = None


class UsageResponse(BaseModel):
    scope: UsageScope
    days: int
    totals: Usage
    by_day: list[DayUsage]
    by_model: list[ModelUsage]


class Model(BaseModel):
    id: str
    provider: str | None = None
    types: list[str]
    context_window: int | None = None
    default_for: list[str]
    deprecated: bool = False
    retires_at: str | None = None
    replacement: str | None = None


class ModelsResponse(BaseModel):
    models: list[Model]
