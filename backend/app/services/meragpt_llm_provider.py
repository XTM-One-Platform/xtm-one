# SPDX-License-Identifier: Apache-2.0

"""The platform MeraGPT LLM provider, fed from a MeraGPT integration.

A company-managed MeraGPT integration can populate the platform's MeraGPT LLM
provider (``app/llm/meragpt_provider.py``) from its API key: its Models tab
creates one with the models picked from MeraGPT's catalog - the decision
models included, which a flow Classify node runs on - or adopts one an admin
made in Settings. The config records the integration
(``LLMProviderConfig.source_integration_id``) and holds a copy of its API
key, copied again on every edit that replaces it
(:func:`~app.services.integration_llm_provider.credential_follower`); a vault
reference is copied as the reference.

The linking itself is the generic mechanism of
``services/integration_llm_provider.py``; this module is the MeraGPT feed and
its lifecycle hook.
"""

from __future__ import annotations

from app.integrations.lifecycle import register_lifecycle
from app.integrations.providers.meragpt import PROVIDER
from app.models.integration import Integration
from app.services import integration_llm_provider as feeds


def _refusal(integration: Integration) -> str | None:
    if not integration.api_key_enc:
        return "Add the integration's MeraGPT API key (mg-live-...) first."
    return None


FEED = feeds.IntegrationFeed(
    integration_provider=PROVIDER,
    llm_provider=PROVIDER,
    label="MeraGPT",
    refusal=_refusal,
    stored_credential=feeds.stored_api_key,
    env_variable="LLM_PROVIDER_MERAGPT_API_KEY",
    current_credential=feeds.current_api_key,
)

#: Copies a replaced API key into the configs the integration feeds, and
#: unlinks them when it is no longer company-managed.
_on_integration_update = feeds.credential_follower(FEED)

register_lifecycle(PROVIDER, on_update=_on_integration_update)
