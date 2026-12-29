# SPDX-License-Identifier: Apache-2.0

"""OAuth callback handler – receives redirects from external providers.

Uses per-entity credentials stored in the DB (not env vars).
The state parameter encodes which entity to update (integration or MCP server),
so we load the correct row and use its client_id/client_secret for token exchange.

Also handles GitHub App installation callbacks, which arrive without a state
parameter (GitHub redirects with ``code``, ``installation_id``, and
``setup_action=install`` after a user installs the app on an org/account).

Also serves the platform's own OAuth Client ID Metadata Document, which names
that callback: what a remote MCP server reads to know this platform as a client.
"""

import asyncio
import contextlib
import logging
import uuid
from datetime import UTC, datetime
from typing import Any, cast
from urllib.parse import urlencode

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import flag_modified

from app.api.v1.integration_catalog import (
    PROVIDER_CATALOG,
    integration_owns_oauth_scopes,
)
from app.core.config import settings
from app.core.database import get_db, release_db_connection_before_loop
from app.core.egress import egress_route
from app.core.security import encrypt_value
from app.core.utils import format_exception_message
from app.integrations.connection_adapter import connection_adapter, connection_adapters
from app.integrations.granted_scopes import missing_scopes, record_granted_scopes, requested_scopes, split_scopes
from app.integrations.oauth import (
    apply_mcp_token_expiry,
    apply_oauth_token_expiry,
    exchange_code_for_tokens_with_integration,
    exchange_code_for_tokens_with_mcp_server,
    get_state_data,
)
from app.integrations.service_token_exchange import oauth_exchange_spec, redeem_code
from app.models.integration import Integration
from app.models.mcp_server import MCPServer
from app.models.user import User
from app.services.audit import log_audit
from app.services.branding import get_cached_branding
from app.services.integration_credentials import (
    is_shared_integration,
    normalize_acting_user_id,
)
from app.services.integration_user_credentials import (
    USER_CREDENTIAL_STATE,
    holder_ref,
    is_per_user,
    may_connect_own_account,
    store_tokens,
    upsert_user_credential,
)
from app.services.mcp_oauth_discovery import CLIENT_DOCUMENT_PATH, client_document
from app.services.relays import integration_egress_route, mcp_server_egress_route

logger = logging.getLogger(__name__)

router = APIRouter()


@router.get(CLIENT_DOCUMENT_PATH.removeprefix("/api/oauth"))
async def client_metadata_document() -> JSONResponse:
    """This platform's OAuth Client ID Metadata Document (MCP 2025-11-25).

    Public: a remote MCP server reads it, with no account here, to know the
    client this platform is. It says the platform's name and redirect URI. A
    platform whose ``BASE_URL`` is not HTTPS has none (404).
    """
    document = client_document(get_cached_branding().name)
    if document is None:
        raise HTTPException(status_code=404, detail="Not Found")
    return JSONResponse(content=document, headers={"Cache-Control": "public, max-age=3600"})


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


async def _record_credential_owner(db: AsyncSession, integration: Integration, authorizing_user_id: str | None) -> bool:
    """Make the integration's owner the user whose token is about to be stored.

    The personal OAuth token rule (``integration_credentials``) trusts
    ``user_id`` as the token's owner. Only a company-managed integration can be
    authorized by someone else than its owner (any admin may re-authorize it):
    the credential then moves to that admin. The previous owner's share consent
    is dropped - it covered THEIR token, not this one - and
    ``acknowledge_share_on_authorize`` records the admin's own once the token
    is stored, since authorizing a shared integration is that choice. Audited.
    Returns whether the owner changed.
    """
    if not authorizing_user_id or not integration.is_company_managed:
        return False
    new_owner = await db.get(User, uuid.UUID(str(authorizing_user_id)))
    if new_owner is None or integration.user_id == new_owner.id:
        return False
    previous_owner_id = integration.user_id
    consent_reset = bool(integration.oauth_share_acknowledged)
    if consent_reset:
        from app.api.v1.integrations import _forget_oauth_share_dismissal

        await _forget_oauth_share_dismissal(db, integration, actor=new_owner)
    integration.user_id = new_owner.id
    integration.oauth_share_acknowledged = False
    await log_audit(
        db,
        user=new_owner,
        action="update",
        entity_type="integration",
        entity_id=integration.id,
        entity_name=integration.name,
        summary=(
            "Re-authorized a company-managed OAuth integration: its credential "
            "owner changed; sharing consent is now the new owner's"
        ),
        details={
            "previous_owner_id": str(previous_owner_id) if previous_owner_id else None,
            "new_owner_id": str(new_owner.id),
            "previous_owner_consent_dropped": consent_reset,
        },
    )
    logger.warning(
        "Company-managed integration %s re-authorized by %s: credential owner %s -> %s, "
        "previous owner's share consent dropped (was %s)",
        integration.id,
        new_owner.id,
        previous_owner_id,
        new_owner.id,
        consent_reset,
    )
    return True


async def store_authorized_tokens(
    db: AsyncSession,
    integration: Integration,
    authorizing_user_id: str | None,
    *,
    access_token: str,
    refresh_token: str | None,
    keep_owner: bool = False,
) -> None:
    """Store the tokens a user's own sign-in produced, as that user's credential.

    *keep_owner*: a designated signer's sign-in (``integration_sign_in_handoff``)
    never moves a company-managed integration to them; the handoff records
    them as the token's holder instead.

    Shared by the OAuth callback and the sign-ins that do not end on it (an
    OpenAPI integration's device code and implicit grant), so every one of them
    records the same owner.
    """
    # Whose credential the row holds until now: whoever connected a token an
    # owner transfer kept, else the owner. Nobody recorded (an
    # owner-less company-managed row) says nothing, and keeps main's behaviour.
    previous_holder = normalize_acting_user_id(integration.oauth_token_owner_id) or normalize_acting_user_id(
        integration.user_id
    )
    held_by_someone_else = previous_holder not in (
        None,
        normalize_acting_user_id(authorizing_user_id),
    )
    if not keep_owner:
        await _record_credential_owner(db, integration, authorizing_user_id)
    # The authorizer is the owner now, so the token is the owner's own.
    integration.oauth_token_owner_id = None
    integration.access_token_enc = encrypt_value(access_token)
    if refresh_token:
        integration.refresh_token_enc = encrypt_value(refresh_token)
    elif held_by_someone_else:
        # A provider may omit the refresh token on re-consent, and the stored one
        # then belongs to whoever held the credential before: refreshing it would
        # bring their access back under the new owner's identity.
        integration.refresh_token_enc = None


async def mark_authorized(db: AsyncSession, integration: Integration, authorizing_user_id: str | None) -> None:
    """Record the sign-in's share consent and the connected status (before the commit)."""
    await acknowledge_share_on_authorize(db, integration, authorizing_user_id)
    integration.status = "connected"
    # Written even when it already reads "connected": a refresh may have
    # recorded a verdict about the replaced tokens since the row was read.
    flag_modified(integration, "status")


async def _handle_integration_callback(
    state_data: dict,
    code: str,
    db: AsyncSession,
) -> RedirectResponse:
    """Handle OAuth callback for integration entities."""
    integration_id = state_data.get("integration_id")
    user_id = state_data.get("user_id")

    if not integration_id:
        raise HTTPException(status_code=400, detail="Missing integration_id in state")

    # A person connecting their own account on an integration whose people
    # each connect theirs: the integration is theirs to see, never
    # theirs to write; the tokens land on their own credential.
    if state_data.get("credential") == USER_CREDENTIAL_STATE:
        integration = await _own_account_integration(db, integration_id, user_id)
        with egress_route(await integration_egress_route(db, integration)):
            return await _complete_integration_callback(integration, state_data, code, db)

    result = await db.execute(
        select(Integration).where(
            Integration.id == uuid.UUID(integration_id),
            Integration.user_id == uuid.UUID(user_id),
        )
    )
    integration = result.scalar_one_or_none()
    if not integration:
        # The designated signer of a pending sign-in handoff (#6106).
        from app.services.integration_sign_in_handoff import signer_handoff

        if await signer_handoff(db, user_id, integration_id) is not None:
            integration = await db.get(Integration, uuid.UUID(integration_id))
    if not integration:
        # Fallback: for company-managed integrations user_id is NULL
        result = await db.execute(
            select(Integration).where(
                Integration.id == uuid.UUID(integration_id),
                # access_restricted: bypass - the row named in a server-issued authorize state.
                Integration.is_company_managed.is_(True),
            )
        )
        integration = result.scalar_one_or_none()
    if not integration:
        raise HTTPException(status_code=404, detail="Integration not found")

    # The code exchange and every lookup that follows reach the provider from
    # the integration's own network when it is routed through a relay.
    with egress_route(await integration_egress_route(db, integration)):
        return await _complete_integration_callback(integration, state_data, code, db)


async def _own_account_integration(db: AsyncSession, integration_id: str, user_id: str | None) -> Integration:
    """The integration a person's own-account sign-in names, when they may still
    connect their own account on it (``may_connect_own_account``, as at
    ``/oauth/start``): its holder or its sharing may have changed since."""
    iid, uid = normalize_acting_user_id(integration_id), normalize_acting_user_id(user_id)
    integration = await db.get(Integration, iid) if iid is not None else None
    user = await db.get(User, uid) if uid is not None else None
    if integration is None or user is None or not await may_connect_own_account(db, user, integration):
        raise HTTPException(status_code=404, detail="Integration not found")
    return integration


async def _complete_integration_callback(
    integration: Integration,
    state_data: dict,
    code: str,
    db: AsyncSession,
) -> RedirectResponse:
    integration_id = state_data.get("integration_id")
    user_id = state_data.get("user_id")
    provider = state_data.get("provider", "")
    # The sign-in of a person's own account: its tokens and what it
    # learns about the account go to their credential, and the integration's
    # configuration is left as it is.
    own_account = state_data.get("credential") == USER_CREDENTIAL_STATE

    logger.warning(
        "OAuth callback for provider=%s integration=%s",
        provider,
        integration_id,
    )

    # For X/Twitter OAuth 2.0 with PKCE, retrieve the code_verifier from state data
    code_verifier: str | None = state_data.get("code_verifier")

    try:
        # A bundle whose service redeems the code itself (``oauth_exchange``,
        # SaaS Manager) gets it handed over instead of exchanged at token_url.
        # Without its code_verifier: no PKCE is generated for custom providers.
        service_exchange = await oauth_exchange_spec(db, integration.provider)
        if service_exchange is not None:
            tokens = await redeem_code(
                service_exchange,
                integration,
                code,
                redirect_uri=f"{settings.base_url}/api/oauth/callback",
            )
        else:
            tokens = await exchange_code_for_tokens_with_integration(integration, code, code_verifier=code_verifier)
    except Exception as exc:
        error_msg = str(exc)
        logger.warning(
            "OAuth token exchange failed for %s integration %s: %s",
            provider,
            integration_id,
            error_msg,
        )
        return _integration_page_redirect(integration, error="token_exchange_failed", provider=provider)

    adapter = connection_adapter(provider)
    # Some answers nest the token of the person who signed in, with what they granted.
    granted = tokens.get(adapter.user_token_key, tokens) if adapter.user_token_key else tokens
    access_token = granted.get("access_token", "")
    refresh_token = granted.get("refresh_token")

    if not access_token:
        raise HTTPException(status_code=400, detail="No access token in provider response")

    target: Any
    if own_account:
        seen_on_connect = None
        target = await upsert_user_credential(db, integration, user_id)
        store_tokens(target, access_token=access_token, refresh_token=refresh_token)
    else:
        from app.services.integration_sign_in_handoff import signer_handoff

        seen_on_connect = (
            await adapter.read_on_connect(db, integration, access_token)
            if adapter.read_on_connect is not None
            else None
        )
        await store_authorized_tokens(
            db,
            integration,
            user_id,
            access_token=access_token,
            refresh_token=refresh_token,
            keep_owner=await signer_handoff(db, user_id, integration.id) is not None,
        )
        target = integration

    # Force-sync scopes to the catalog definition (single source of truth).
    # The authorize URL already requested the catalog scopes; here we persist
    # them so the instance is fully aligned regardless of what the provider
    # echoes back (some providers omit meta-scopes like offline_access).
    # For GitHub Apps, catalog scopes are intentionally empty — clear any
    # stale scopes from older authorizations so the token is a proper App
    # user-to-server token (which shows "with [App Name]" on GitHub).
    # Imported providers and OpenAPI integrations own their scopes (from the
    # imported spec, stored on the integration) — there is no catalog value
    # to sync to, and clearing them would break the next authorization.
    catalog = PROVIDER_CATALOG.get(provider, {})
    if not own_account and not integration_owns_oauth_scopes(provider):
        catalog_scopes = requested_scopes(cast("dict[str, Any]", catalog), integration.extra_config_enc) or ""
        integration.scopes = catalog_scopes or None

    apply_oauth_token_expiry(target, tokens)
    # What the person actually granted (a granular consent screen lets them
    # untick a scope).
    record_granted_scopes(target, granted, keep_when_absent=False)

    if adapter.after_authorize is not None:
        await adapter.after_authorize(target, access_token)

    if seen_on_connect and adapter.record_on_connect is not None:
        adapter.record_on_connect(integration, seen_on_connect)

    signed_in = await db.get(User, uuid.UUID(str(user_id))) if own_account else None
    if signed_in is not None:
        await log_audit(
            db,
            user=signed_in,
            action="update",
            entity_type="integration",
            entity_id=integration.id,
            entity_name=integration.name,
            summary=f"Connected their own account to '{integration.name}'",
            details={"credential": "own_account"},
        )
    await _audit_oauth_connect(db, integration, target, user_id, own_account=own_account)
    handoff_done = None
    if not own_account:
        await mark_authorized(db, integration, user_id)
        from app.services.integration_sign_in_handoff import complete_on_sign_in

        # The designated signer's sign-in closes its handoff in this transaction.
        handoff_done = await complete_on_sign_in(db, integration, user_id)
    await db.commit()
    if handoff_done is not None:
        from app.services.integration_sign_in_handoff import publish_connected

        await publish_connected(handoff_done)

    from app.services.token_refresh import clear_refresh_cooldown, refresh_cooldown_key

    await clear_refresh_cooldown(refresh_cooldown_key(holder_ref(target)))
    if adapter.forget_delegated_tokens is not None:
        # A new grant (often right after an admin consent): the per-audience
        # tokens redeemed from the old one lack its permissions (#2386).
        await adapter.forget_delegated_tokens(holder_ref(target))

    return _integration_page_redirect(integration, connected=provider)


async def _audit_oauth_connect(
    db: AsyncSession,
    integration: Integration,
    target: Any,
    user_id: str | None,
    *,
    own_account: bool,
) -> None:
    """Audit an OAuth (re)connect with the scopes requested, granted and missing.

    A declined scope is the usual cause of a 403 right after a reconnect; the
    entry says whether the sign-in obtained what the integration asks for.
    """
    try:
        actor = await db.get(User, uuid.UUID(str(user_id)))
    except (TypeError, ValueError):
        actor = None
    if actor is None:
        return
    catalog = PROVIDER_CATALOG.get(integration.provider, {})
    requested = integration.scopes or catalog.get("scopes")
    granted = getattr(target, "granted_scopes", None)
    missing = missing_scopes(requested, granted, catalog.get("optional_scopes"))
    summary = f"Connected the OAuth account of '{integration.name}'"
    if missing:
        summary += f": {len(missing)} requested scope(s) not granted"
    await log_audit(
        db,
        user=actor,
        action="connect",
        entity_type="integration",
        entity_id=integration.id,
        entity_name=integration.name,
        summary=summary,
        details={
            "credential": "own_account" if own_account else "integration",
            "requested_scopes": split_scopes(requested),
            "granted_scopes": None if granted is None else split_scopes(granted),
            "missing_scopes": missing,
        },
    )


def _integration_page_redirect(integration: Integration, **query: str) -> RedirectResponse:
    """Back to the integration's own page, where its sign-in started.

    The path is this platform's page of the row the callback loaded - its id,
    never text from the state or the provider - and the query is encoded, so
    the browser cannot be sent anywhere else.
    """
    frontend_url = (settings.frontend_url or settings.base_url).rstrip("/")
    return RedirectResponse(url=f"{frontend_url}/integrations/{uuid.UUID(str(integration.id))}?{urlencode(query)}")


async def acknowledge_share_on_authorize(db: AsyncSession, integration: Integration, authorizer_id: str | None) -> None:
    """Record consent when a shared OAuth integration is authorized by its owner.

    Connecting an integration that is already shared (group, per-user grant,
    company-managed) makes the new token work for everyone it is shared with,
    the owner - or an admin, for a company-managed one -
    chooses that by authorizing it, and the Connect button says so. Anyone
    else's authorization is left unacknowledged, and so is any authorization
    of an integration whose people each connect their own account:
    its owner chose that its account is never lent, and re-authorizing does
    not change that choice.
    """
    if integration.auth_type != "oauth" or integration.oauth_share_acknowledged or is_per_user(integration):
        return
    if not is_shared_integration(integration):
        return
    try:
        authorizer = uuid.UUID(str(authorizer_id))
    except (TypeError, ValueError):
        return
    if integration.user_id == authorizer:
        integration.oauth_share_acknowledged = True
        return
    if integration.is_company_managed:
        user = await db.get(User, authorizer)
        if user is not None and user.role == "admin":
            integration.oauth_share_acknowledged = True


async def _handle_mcp_server_callback(
    state_data: dict,
    code: str,
    db: AsyncSession,
) -> RedirectResponse:
    """Handle OAuth callback for MCP server entities."""
    entity_id = state_data.get("entity_id")
    user_id = state_data.get("user_id")

    if not entity_id:
        raise HTTPException(status_code=400, detail="Missing entity_id in state")

    if state_data.get("credential") == "per_user":
        return await _handle_mcp_user_credential_callback(state_data, code, db)

    result = await db.execute(
        select(MCPServer).where(
            MCPServer.id == uuid.UUID(entity_id),
            MCPServer.user_id == uuid.UUID(user_id),
        )
    )
    mcp_server = result.scalar_one_or_none()
    if mcp_server is not None and mcp_server.credential_mode == "per_user":
        # Switched to per_user while this authorization was in flight: the
        # account authorized was meant to be shared, and nothing is shared now.
        mcp_server = None
    if not mcp_server:
        # Fallback: for company-managed servers user_id is NULL, so the owner
        # match above never hits. The admin gate ran when this flow was
        # started (``start_mcp_oauth``), and the state token that carried us
        # here was minted only after it passed.
        result = await db.execute(
            select(MCPServer).where(
                MCPServer.id == uuid.UUID(entity_id),
                MCPServer.is_company_managed.is_(True),
                MCPServer.credential_mode != "per_user",
            )
        )
        mcp_server = result.scalar_one_or_none()
    if not mcp_server:
        raise HTTPException(status_code=404, detail="MCP server not found")

    frontend_url = settings.frontend_url or settings.base_url

    try:
        with egress_route(await mcp_server_egress_route(db, mcp_server)):
            tokens = await exchange_code_for_tokens_with_mcp_server(
                mcp_server,
                code,
                # PKCE verifier for a public client — stored alongside the state
                # when the authorization request was built.
                code_verifier=state_data.get("code_verifier"),
            )
    except Exception as exc:
        detail = ""
        if isinstance(exc, httpx.HTTPStatusError):
            with contextlib.suppress(Exception):
                detail = exc.response.text or ""
        logger.warning(
            "OAuth token exchange failed for MCP server %s: %s",
            entity_id,
            format_exception_message(exc),
        )
        # A dynamically registered client is disposable, and authorization
        # servers do forget them (expiry, garbage collection, a bounded
        # registration table). Discard ours so the next Connect re-registers
        # instead of failing forever against a client_id nobody remembers.
        if "invalid_client" in detail:
            from app.services.mcp_oauth_discovery import forget_dynamic_client

            await forget_dynamic_client(db, mcp_server)
        return RedirectResponse(url=f"{frontend_url}/mcp-servers/{entity_id}?error=token_exchange_failed")

    access_token = tokens.get("access_token", "")
    refresh_token = tokens.get("refresh_token")
    scope = tokens.get("scope", "")

    if not access_token:
        logger.warning("MCP server %s OAuth callback returned no access token", entity_id)
        return RedirectResponse(url=f"{frontend_url}/mcp-servers/{entity_id}?error=no_access_token")

    mcp_server.access_token_enc = encrypt_value(access_token)
    if refresh_token:
        mcp_server.refresh_token_enc = encrypt_value(refresh_token)
    if scope:
        mcp_server.scopes = scope
    apply_mcp_token_expiry(mcp_server, tokens)
    mcp_server.oauth_status = "connected"
    # Written even when it already reads "connected": a refresh may have
    # recorded a verdict about the replaced tokens since the row was read.
    flag_modified(mcp_server, "oauth_status")
    # Commit the credentials before anything else can fail: the authorization
    # is the irreplaceable part (it cost the user a browser round-trip), while
    # the tool catalog below can always be rebuilt with one click.
    await db.commit()

    from app.services.token_refresh import clear_refresh_cooldown, mcp_refresh_cooldown_key

    await clear_refresh_cooldown(mcp_refresh_cooldown_key(mcp_server.id))

    await _discover_tools_after_authorization(db, mcp_server)

    return RedirectResponse(url=f"{frontend_url}/mcp-servers/{entity_id}?connected=true")


async def _handle_mcp_user_credential_callback(
    state_data: dict,
    code: str,
    db: AsyncSession,
) -> RedirectResponse:
    """Store the account a person authorized on a ``per_user`` MCP server as their own.

    The server must still be ``per_user`` and visible to that person (it may
    have been unshared or switched back while the browser was away); the token
    lands on their ``MCPServerUserCredential``, never on the server row, and
    the server's tool catalog is left as it is (each person's catalog may
    differ; Discover tools stays the manager's).
    """
    from app.api.v1.helpers import get_user_group_ids, user_visible_filter
    from app.integrations.oauth import apply_mcp_token_expiry
    from app.models.mcp_server_user_credential import MCPServerUserCredential
    from app.services.mcp_user_credentials import is_per_user, mcp_holder_key, user_credential
    from app.services.token_refresh import clear_refresh_cooldown, mcp_refresh_cooldown_key

    entity_id = state_data["entity_id"]
    try:
        user_uuid = uuid.UUID(str(state_data.get("user_id")))
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid state") from None
    user = await db.get(User, user_uuid)
    if user is None:
        raise HTTPException(status_code=404, detail="MCP server not found")
    group_ids = await get_user_group_ids(db, user.id)
    mcp_server = await db.scalar(
        select(MCPServer).where(
            MCPServer.id == uuid.UUID(entity_id),
            user_visible_filter(MCPServer, user.id, group_ids, is_admin=bool(user.is_admin)),
        )
    )
    if mcp_server is None or not is_per_user(mcp_server):
        raise HTTPException(status_code=404, detail="MCP server not found")

    frontend_url = settings.frontend_url or settings.base_url
    try:
        with egress_route(await mcp_server_egress_route(db, mcp_server)):
            tokens = await exchange_code_for_tokens_with_mcp_server(
                mcp_server, code, code_verifier=state_data.get("code_verifier")
            )
    except Exception as exc:
        detail = ""
        if isinstance(exc, httpx.HTTPStatusError):
            with contextlib.suppress(Exception):
                detail = exc.response.text or ""
        logger.warning(
            "OAuth token exchange failed for a person's account on MCP server %s: %s",
            entity_id,
            format_exception_message(exc),
        )
        if "invalid_client" in detail:
            from app.services.mcp_oauth_discovery import forget_dynamic_client

            await forget_dynamic_client(db, mcp_server)
        return RedirectResponse(url=f"{frontend_url}/mcp-servers/{entity_id}?error=token_exchange_failed")

    access_token = tokens.get("access_token", "")
    if not access_token:
        return RedirectResponse(url=f"{frontend_url}/mcp-servers/{entity_id}?error=no_access_token")

    credential = await user_credential(db, mcp_server.id, user.id)
    if credential is None:
        credential = MCPServerUserCredential(id=uuid.uuid4(), server_id=mcp_server.id, user_id=user.id)
        credential.server = mcp_server
        db.add(credential)
    credential.access_token_enc = encrypt_value(access_token)
    if tokens.get("refresh_token"):
        credential.refresh_token_enc = encrypt_value(tokens["refresh_token"])
    if tokens.get("scope"):
        credential.granted_scopes = tokens["scope"]
    apply_mcp_token_expiry(credential, tokens)
    credential.oauth_status = "connected"
    flag_modified(credential, "oauth_status")
    cooldown_key = mcp_refresh_cooldown_key(mcp_holder_key(credential))
    await log_audit(
        db,
        user=user,
        action="update",
        entity_type="mcp_server",
        entity_id=mcp_server.id,
        entity_name=mcp_server.name,
        summary=f"Connected their own account to MCP server '{mcp_server.name}'",
    )
    await db.commit()
    await clear_refresh_cooldown(cooldown_key)
    return RedirectResponse(url=f"{frontend_url}/mcp-servers/{entity_id}?connected=true")


# Bounded well below the MCP client's own 60s connect ceiling: this runs while
# the browser sits on the callback waiting to be redirected, so a sluggish
# server must cost a moment, not a minute. Past the budget the catalog is
# simply left for "Discover Tools" to fetch.
_POST_AUTH_DISCOVERY_TIMEOUT_SECS = 20


async def _discover_tools_after_authorization(db: AsyncSession, mcp_server: MCPServer) -> None:
    """Populate the tool catalog now that a token exists — best effort.

    Without this the flow ends on a freshly connected server showing no tools
    at all, and the operator has to guess that "Discover Tools" is the missing
    step. It also *replaces* any catalog gathered before authorization: a
    server that answers ``tools/list`` to anyone may well have returned a
    reduced or stubbed set, so the post-authorization listing is the
    authoritative one.

    Never raises. A failure here leaves a perfectly usable connection whose
    catalog is one click away.
    """
    if mcp_server.transport not in ("sse", "streamable_http"):
        return

    from app.api.v1.helpers import build_mcp_runtime
    from app.tools.mcp_client import MCPManager

    # The commit above already ended the transaction; hand the pooled
    # connection back explicitly so it is not pinned across the MCP round-trip.
    await release_db_connection_before_loop(db)

    try:
        runtime = await build_mcp_runtime(mcp_server)
        # Run as a child task so the timeout cancels *it*: test_connection
        # deliberately catches BaseException (to recover a hidden 401), and a
        # cancellation delivered directly to it could be absorbed there.
        result = await asyncio.wait_for(
            asyncio.create_task(MCPManager().test_connection(runtime)),
            timeout=_POST_AUTH_DISCOVERY_TIMEOUT_SECS,
        )
    except Exception as exc:
        logger.warning(
            "Post-authorization tool discovery failed for MCP server %s: %s",
            mcp_server.id,
            format_exception_message(exc),
        )
        return

    tools = result.get("tools")
    if not tools:
        logger.info(
            "MCP server %s authorized but returned no tools (status=%s)",
            mcp_server.id,
            result.get("status"),
        )
        return

    mcp_server.discovered_tools = tools
    mcp_server.tools_discovered_at = datetime.now(UTC)
    await db.commit()
    logger.info(
        "Discovered %d tool(s) for MCP server %s after authorization",
        len(tools),
        mcp_server.id,
    )


# The authorization-server error codes (RFC 6749 §4.1.2.1, OpenID Connect) that
# mean nobody granted the access asked for, as opposed to a broken request.
_NOT_GRANTED_ERRORS = frozenset({"access_denied", "consent_required"})


async def _handle_provider_refusal(request: Request, state: str | None) -> RedirectResponse:
    """The provider answered a sign-in with ``error`` instead of a code.

    The browser goes back to the page the sign-in started from (the integrations
    list when the state has expired: an approval screen can outlive it) with one
    of our own two error codes. The provider's texts are anyone's to write in
    this URL, so they are logged and never shown.
    """
    error = request.query_params.get("error", "")
    state_data = (await get_state_data(state) if state else None) or {}
    logger.warning(
        "OAuth authorization refused by the provider (provider=%s): error=%r description=%r",
        state_data.get("provider"),
        error[:100],
        request.query_params.get("error_description", "")[:500],
    )

    path = "integrations"
    if state_data.get("entity_type") == "mcp_server":
        if state_data.get("entity_id"):
            path = f"mcp-servers/{uuid.UUID(state_data['entity_id'])}"
    elif state_data.get("integration_id"):
        path = f"integrations/{uuid.UUID(state_data['integration_id'])}"

    code = "authorization_denied" if error in _NOT_GRANTED_ERRORS else "authorization_failed"
    frontend_url = (settings.frontend_url or settings.base_url).rstrip("/")
    return RedirectResponse(url=f"{frontend_url}/{path}?{urlencode({'error': code})}")


@router.get("/callback")
async def oauth_callback(
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """Unified OAuth callback for all providers and entity types.

    Handles five flows:
    1. Standard OAuth (has ``state``): dispatch by entity type (integration or MCP server)
    2. GitHub App installation (has ``setup_action=install`` + ``installation_id``, no ``state``)
    3. OAuth2 implicit grant (no query at all): the token is in the URL
       fragment, which never reaches the server. The browser is redirected
       to the frontend's implicit page — a redirect keeps the fragment — and
       that page posts the token back with the state
       (``POST /api/v1/integrations/openapi/oauth/implicit``).
    4. Refusal (``error`` and no ``code``: declined or unapproved consent,
       refused request): back to the page the sign-in started from
    5. Otherwise: 400 error
    """
    if not request.query_params:
        frontend_url = settings.frontend_url or settings.base_url
        return RedirectResponse(url=f"{frontend_url}/oauth/implicit")

    code = request.query_params.get("code")
    state = request.query_params.get("state")

    # --- App installed from the provider's own pages (no state) ---
    setup_action = request.query_params.get("setup_action")
    installation_id = request.query_params.get("installation_id")

    if setup_action == "install" and installation_id and code and not state:
        for _, adapter in connection_adapters():
            if adapter.app_installed is not None:
                return await adapter.app_installed(code, installation_id, db, request)

    if not code and request.query_params.get("error"):
        return await _handle_provider_refusal(request, state)

    # --- Standard OAuth callback (requires state) ---
    if not code or not state:
        raise HTTPException(status_code=400, detail="Missing code or state")

    state_data = await get_state_data(state)
    if not state_data:
        raise HTTPException(status_code=400, detail="Invalid or expired state")

    # Determine entity type — default to "integration" for backward compatibility
    entity_type = state_data.get("entity_type", "integration")

    if entity_type == "mcp_server":
        return await _handle_mcp_server_callback(state_data, code, db)
    else:
        return await _handle_integration_callback(state_data, code, db)
