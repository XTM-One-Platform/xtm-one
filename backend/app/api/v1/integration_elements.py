# SPDX-License-Identifier: Apache-2.0

"""Integration element listing – proxy to provider APIs for selectable items.

Provides endpoints for listing selectable elements from provider APIs
(e.g. Teams channels, Slack channels, GitHub repos) that users can bind
to assignments.
"""

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_user
from app.api.v1.helpers import get_user_integration
from app.api.v1.integration_catalog import PROVIDER_CATALOG
from app.core.database import get_db
from app.core.egress import egress_route
from app.core.security import decrypt_value
from app.integrations.connection_adapter import UnusableCredentialError, connection_adapter
from app.integrations.http import (
    EmptyBearerTokenError,
    normalize_bearer_token,
)
from app.models.user import User
from app.services.integration_user_credentials import usable_credential_holder
from app.services.relays import integration_egress_route
from app.services.vault import reveal_field

element_router = APIRouter()

# An integration whose credential is blank, expired or incomplete is refused
# with 403 and a re-authorize message. Never 401: the frontend's shared error
# handler reads a 401 as the user's own session ending (clears the token and
# redirects to /login), so a provider credential problem signed the user out
# of the trigger editor (#11106). The pickers render a 403 inline.
INTEGRATION_CREDENTIAL_UNUSABLE_STATUS = 403


@element_router.get("/{integration_id}/elements")
async def list_integration_elements(
    integration_id: str,
    element_type: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """List selectable elements for an integration (e.g. Teams channels, Slack channels, GitHub repos).

    This proxies to the provider's API using the integration's stored credentials
    and returns a flat list of elements the user can bind to a assignment.
    """
    row = await get_user_integration(db, user.id, integration_id, is_admin=user.is_admin)
    # The caller's credential: the integration's, or their own on one whose
    # people each connect their own account.
    integration = await usable_credential_holder(db, row, user.id, is_admin=user.is_admin)

    # Validate element_type is supported for this provider
    catalog = PROVIDER_CATALOG.get(integration.provider, {})
    supported_types = [et["type"] for et in catalog.get("element_types", [])]
    if element_type not in supported_types:
        raise HTTPException(
            status_code=400,
            detail=f"Element type '{element_type}' is not supported for provider '{integration.provider}'. "
            f"Supported: {supported_types}",
        )

    # Resolve the credential, failing fast with a clear refusal when it is
    # blank so an empty ``Bearer `` header can never be built downstream (httpx
    # rejects it with an opaque LocalProtocolError → HTTP 500). The refusal is
    # a 403, never a 401: the app reads a 401 as ITS session ending and signs
    # the user out, while this is the integration's credential (#11106).
    token: str | None = None
    if integration.access_token_enc:
        token = decrypt_value(integration.access_token_enc)
    elif integration.api_key_enc:
        token = await reveal_field(integration, "api_key_enc") or ""
    try:
        token = normalize_bearer_token(token)
    except EmptyBearerTokenError as exc:
        raise HTTPException(status_code=INTEGRATION_CREDENTIAL_UNUSABLE_STATUS, detail=str(exc)) from exc

    # A provider whose API takes more than the access token (a site id beside it)
    # assembles the form its listers read, or says what the credential lacks.
    element_token = connection_adapter(integration.provider).element_token
    if element_token is not None:
        try:
            token = await element_token(integration, token)
        except UnusableCredentialError as exc:
            raise HTTPException(status_code=INTEGRATION_CREDENTIAL_UNUSABLE_STATUS, detail=str(exc)) from exc

    with egress_route(await integration_egress_route(db, row)):
        elements = await _list_provider_elements(integration.provider, element_type, token)
    return {"elements": elements, "element_type": element_type}


async def _list_provider_elements(
    provider: str,
    element_type: str,
    token: str,
) -> list[dict]:
    """Fetch selectable elements from a provider's API."""
    lister = connection_adapter(provider).element_listers.get(element_type)
    if lister is None:
        return []
    try:
        return await lister(token)
    except EmptyBearerTokenError as exc:
        # Defense in depth: no illegal ``"Bearer "`` header reaches a provider.
        raise HTTPException(status_code=INTEGRATION_CREDENTIAL_UNUSABLE_STATUS, detail=str(exc)) from exc
