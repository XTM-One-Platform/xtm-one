# SPDX-License-Identifier: Apache-2.0

"""Schemas of the routes through which an integration feeds a platform LLM provider.

Shared by the consoles whose integration holds what a provider runs on and
whose model ids are the provider's own names (Abliteration, MeraGPT, OVHcloud
AI Endpoints): the
routes are ``api/v1/integration_llm_feed.py``. OpenRouter and LM Studio keep
request models of their own, which validate their providers' id formats.
"""

from __future__ import annotations

import uuid
from typing import Annotated

from app.api.v1.schemas.openrouter import (MAX_SELECTED_MODELS,
                                           LinkableProvider, OfferedModelId,
                                           ProviderModelsRequest)
from app.api.v1.schemas.settings import LLMProviderResponse
from pydantic import (AfterValidator, BaseModel, ConfigDict, Field,
                      model_validator)

__all__ = ["FeedStatus", "LinkProviderRequest", "LinkableProvider", "ProviderModelsRequest"]


def _unique(models: list[str]) -> list[str]:
    if len(set(models)) != len(models):
        raise ValueError("lists a model twice")
    return models


class FeedStatus(BaseModel):
    """What a console's overview says of the platform LLM provider its integration feeds."""

    #: The viewer may feed the platform LLM provider from this integration.
    can_link_provider: bool = False
    #: Why the integration may not feed it, when it may not (any viewer).
    link_refusal: str | None = None
    llm_providers: list[LLMProviderResponse] = Field(default_factory=list)
    #: Configs of the provider made in Settings that this integration may adopt
    #: (listed for a viewer who may link only).
    adoptable_providers: list[LinkableProvider] = Field(default_factory=list)


class LinkProviderRequest(BaseModel):
    """Create the platform provider from the integration, or adopt ``provider_config_id``.

    The models must be in the integration's catalog: the route checks them.
    """

    model_config = ConfigDict(extra="forbid")

    provider_config_id: uuid.UUID | None = None
    display_name: str | None = Field(default=None, max_length=120)
    available_models: Annotated[list[OfferedModelId], AfterValidator(_unique)] = Field(
        default_factory=list, max_length=MAX_SELECTED_MODELS
    )
    default_model: OfferedModelId | None = None

    @model_validator(mode="after")
    def _consistent(self) -> LinkProviderRequest:
        if self.provider_config_id is not None and (self.available_models or self.default_model or self.display_name):
            raise ValueError("adopting a provider keeps its own models and name")
        if self.default_model and self.default_model not in self.available_models:
            raise ValueError("default_model must be one of available_models")
        return self
