# SPDX-License-Identifier: Apache-2.0

"""The platform Abliteration LLM provider, fed from an Abliteration integration.

A company-managed Abliteration integration with a Project API key (``ak_...``)
can populate the platform's Abliteration LLM provider
(``app/llm/abliteration_provider.py``): its Models tab creates one from the
models of the key's project, or adopts one an admin made in Settings. The
config records the integration (``LLMProviderConfig.source_integration_id``)
and holds a copy of the **Project API key** - the Admin API key the console
reads the organization with is refused for inference. Every edit of the
integration that replaces the Project API key copies it again
(:func:`~app.services.integration_llm_provider.credential_follower`); a vault
reference is copied as the reference, which the config resolves where it is
used.

The linking itself is the generic mechanism of
``services/integration_llm_provider.py``; this module is the Abliteration feed
and its lifecycle hook.
"""

from __future__ import annotations

import logging

from app.core.security import decrypt_json
from app.integrations.lifecycle import register_lifecycle
from app.integrations.providers.abliteration import PROJECT_KEY_FIELD, PROVIDER
from app.models.integration import Integration
from app.services import integration_llm_provider as feeds
from app.services.integration_llm_provider import LinkRefusedError
from app.services.vault import reference_problem

logger = logging.getLogger(__name__)

NO_PROJECT_KEY = (
    "Add the integration's Abliteration Project API key (ak_...) first: the provider runs on it, "
    "the Admin API key is refused for inference."
)


def _project_key(integration: Integration) -> str | None:
    """The Project API key of the integration's extra config as stored (a vault reference stays one)."""
    if not integration.extra_config_enc:
        return None
    try:
        extra = decrypt_json(integration.extra_config_enc)
    except Exception:
        logger.warning("Abliteration integration %s: extra config unreadable", integration.id)
        return None
    value = extra.get(PROJECT_KEY_FIELD) if isinstance(extra, dict) else None
    return value.strip() if isinstance(value, str) and value.strip() else None


def _refusal(integration: Integration) -> str | None:
    return None if _project_key(integration) else NO_PROJECT_KEY


def _stored_project_key(integration: Integration) -> str:
    key = _project_key(integration)
    if key is None:
        raise LinkRefusedError(NO_PROJECT_KEY)
    if problem := reference_problem(key):
        raise LinkRefusedError(f"The integration's Project API key cannot feed the provider: {problem}", status=422)
    return key


FEED = feeds.IntegrationFeed(
    integration_provider=PROVIDER,
    llm_provider=PROVIDER,
    label="Abliteration",
    refusal=_refusal,
    stored_credential=_stored_project_key,
    env_variable="LLM_PROVIDER_ABLITERATION_API_KEY",
    current_credential=_project_key,
)

#: Copies a replaced Project API key into the configs the integration feeds,
#: and unlinks them when it is no longer company-managed.
_on_integration_update = feeds.credential_follower(FEED)

register_lifecycle(PROVIDER, on_update=_on_integration_update)
