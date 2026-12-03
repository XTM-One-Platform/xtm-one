# SPDX-License-Identifier: Apache-2.0

"""Schemas of the Abliteration console (``api/v1/abliteration.py``).

The answers carry what ``integrations/providers/abliteration.py`` normalized:
every field typed on the way in. The requests are bounded here, before any
value reaches Abliteration.
"""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.api.v1.schemas.integration_llm_feed import FeedStatus
from app.integrations.providers.abliteration import MAX_DAYS


class ConsoleError(BaseModel):
    code: str
    message: str


class Organization(BaseModel):
    id: str | None = None
    name: str | None = None
    created_at: str | None = None


class Balance(BaseModel):
    available_usd: float
    reserved_usd: float
    owed_usd: float
    standing_status: str | None = None


class SpendLimit(BaseModel):
    scope: str | None = None
    project_id: str | None = None
    amount_usd: float | None = None
    period: str = "monthly"
    status: str | None = None
    alert_threshold_percent: float | None = None
    updated_at: str | None = None


class Credits(BaseModel):
    total_credits_usd: float
    total_usage_usd: float
    remaining_usd: float


class OverviewResponse(FeedStatus):
    """The account at a glance; a part Abliteration refused comes with its error instead.

    With the platform Abliteration LLM provider this integration feeds (``FeedStatus``).
    """

    organization: Organization | None = None
    organization_error: ConsoleError | None = None
    balance: Balance | None = None
    balance_error: ConsoleError | None = None
    spend_limit: SpendLimit | None = None
    spend_limit_error: ConsoleError | None = None
    month_to_date_usd: float | None = None
    month_to_date_error: ConsoleError | None = None
    credits: Credits | None = None
    credits_error: ConsoleError | None = None
    has_project_key: bool
    #: The account holder (an admin for a company-managed integration, its owner otherwise)
    #: creates and revokes keys and changes spend limits.
    can_manage_account: bool


class SeriesPoint(BaseModel):
    x: str
    y: float


class Series(BaseModel):
    name: str
    points: list[SeriesPoint]


class CostsResponse(BaseModel):
    days: int
    group_by: str
    total_usd: float
    series: list[Series]
    truncated: bool


class UsageRow(BaseModel):
    model: str
    requests: int
    input_tokens: int
    cached_input_tokens: int
    output_tokens: int
    total_tokens: int


class UsageResponse(BaseModel):
    days: int
    total_requests: int
    total_input_tokens: int
    total_cached_input_tokens: int
    total_output_tokens: int
    rows: list[UsageRow]
    daily: list[Series]
    truncated: bool


class Project(BaseModel):
    id: str
    name: str | None = None
    status: str | None = None
    created_at: str | None = None
    archived_at: str | None = None
    spend_limit: SpendLimit | None = None
    cost_usd: float = 0.0


class ProjectsResponse(BaseModel):
    days: int
    projects: list[Project]
    truncated: bool
    #: Set when the projects' spend limits or costs could not be read (a missing permission).
    limits_error: ConsoleError | None = None
    costs_error: ConsoleError | None = None


class ApiKey(BaseModel):
    id: str
    name: str | None = None
    redacted_value: str | None = None
    status: str | None = None
    created_at: str | None = None
    last_used_at: str | None = None
    expires_at: str | None = None
    permissions: list[str] = Field(default_factory=list)
    project_id: str | None = None
    project_name: str | None = None


class KeysResponse(BaseModel):
    keys: list[ApiKey]
    truncated: bool


class CreateKeyRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    name: Annotated[str, Field(min_length=1, max_length=120)]
    expires_at: datetime | None = None

    @field_validator("expires_at")
    @classmethod
    def _future(cls, value: datetime | None) -> datetime | None:
        if value is None:
            return value
        if value.tzinfo is None:
            value = value.replace(tzinfo=UTC)
        if value <= datetime.now(UTC):
            raise ValueError("expires_at must be in the future")
        return value


class CreatedKeyResponse(BaseModel):
    key: ApiKey
    #: The key itself. Abliteration shows it once: it is not stored here either.
    secret: str


class SpendLimitRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    #: USD per month: up to 12 integer digits and 6 decimals, as the API takes it.
    amount_usd: Annotated[Decimal, Field(gt=0, lt=Decimal(10) ** 12, max_digits=18, decimal_places=6)]
    alert_threshold_percent: Annotated[float | None, Field(default=None, ge=0, le=100)] = None


class Policy(BaseModel):
    id: str
    name: str | None = None
    description: str | None = None
    state: str | None = None
    current_version: int | None = None
    has_unpublished_changes: bool = False
    updated_at: str | None = None


class PoliciesResponse(BaseModel):
    policies: list[Policy]
    truncated: bool


class Model(BaseModel):
    id: str
    name: str | None = None
    context_length: int | None = None
    max_output_length: int | None = None
    input_modalities: list[str] = Field(default_factory=list)
    supported_features: list[str] = Field(default_factory=list)
    prompt_per_million: float | None = None
    completion_per_million: float | None = None
    cached_input_per_million: float | None = None
    is_ready: bool = False
    available: bool = False


class ModelsResponse(BaseModel):
    models: list[Model]


DaysQuery = Annotated[int, Field(ge=1, le=MAX_DAYS)]
CostGroup = Literal["total", "project", "line_item"]
