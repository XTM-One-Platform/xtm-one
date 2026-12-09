# SPDX-License-Identifier: Apache-2.0

"""The platform OVHcloud AI Endpoints LLM provider, fed from an OVHcloud AI Endpoints integration.

A company-managed OVHcloud AI Endpoints integration can populate the
platform's OVHcloud AI Endpoints LLM provider
(``app/llm/ovhcloud_ai_endpoints_provider.py``) from its API key: its Models
tab creates one with the chat models picked from the catalog, or adopts one an
admin made in Settings. The config records the integration
(``LLMProviderConfig.source_integration_id``) and holds a copy of its API
key, copied again on every edit that replaces it
(:func:`~app.services.integration_llm_provider.credential_follower`); a vault
reference is copied as the reference.

The linking itself is the generic mechanism of
``services/integration_llm_provider.py``; this module is the OVHcloud AI
Endpoints feed and its lifecycle hook.
"""

from __future__ import annotations

from app.integrations.lifecycle import register_lifecycle
from app.integrations.providers.ovhcloud_ai_endpoints import PROVIDER
from app.models.integration import Integration
from app.services import integration_llm_provider as feeds


def _refusal(integration: Integration) -> str | None:
    if not integration.api_key_enc:
        return "Add the integration's OVHcloud AI Endpoints API key first."
    return None


FEED = feeds.IntegrationFeed(
    integration_provider=PROVIDER,
    llm_provider=PROVIDER,
    label="OVHcloud AI Endpoints",
    refusal=_refusal,
    stored_credential=feeds.stored_api_key,
    env_variable="LLM_PROVIDER_OVHCLOUD_AI_ENDPOINTS_API_KEY",
    current_credential=feeds.current_api_key,
)

#: Copies a replaced API key into the configs the integration feeds, and
#: unlinks them when it is no longer company-managed.
_on_integration_update = feeds.credential_follower(FEED)

register_lifecycle(PROVIDER, on_update=_on_integration_update)
