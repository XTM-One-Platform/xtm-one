# Copyright (c) 2025-2026 Filigran SAS
#
# This file is part of the XTM One Enterprise Edition ("EE") and is
# licensed under the XTM One Enterprise Edition License (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://github.com/XTM-One-Platform/xtm-one/blob/main/LICENSE
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.

"""Tokens redeemed from a delegated Microsoft Entra ID grant, one per audience.

A Microsoft access token is bound to one API. The refresh token of a delegated
grant is not, so the tools of a provider that spans several APIs (Defender,
Sentinel, Purview, SharePoint media behind Microsoft 365) redeem it on demand
for the audience they call. Audiences are an allow list, tokens are cached per
token holder, and a rotated refresh token is stored back.
"""

from __future__ import annotations

import contextlib
import logging
import re
from collections.abc import Awaitable, Callable, Iterable
from typing import Any

import httpx

from app.core.constants import TRUNCATE_SNIPPET
from app.core.egress import egress_client
from app.core.security import decrypt_value, encrypt_value
from app.core.utils import format_exception_message
from app.integrations import entra_token_errors
from app.services.integration_user_credentials import integration_of, load_token_holder
from app.services.vault import SecretUnavailableError, reveal_field, reveal_json_field

logger = logging.getLogger(__name__)


async def _reveal_extra(holder: Any) -> dict[str, Any]:
    """*holder*'s ``extra_config``, every vault reference in it resolved."""
    extra = await reveal_json_field(holder, "extra_config_enc")
    return extra if isinstance(extra, dict) else {}


# Real SharePoint Online hosts are ``<tenant>.sharepoint.<tld>`` with a single
# tenant label and a known top-level domain (commercial ``.com``, GCC High
# ``.us``, legacy Germany ``.de``, 21Vianet China ``.cn``). The previous
# open-ended ``\.sharepoint(?:\.[A-Za-z]+)+`` allowed a multi-segment suffix and
# so matched look-alikes such as ``evil.sharepoint.com.evil.com``. Since this
# host becomes an OAuth scope audience (``https://{host}/.default``) and the
# base of SharePoint HTTP requests, pin it to a single tenant label + bounded
# TLD so an unexpected host can never be used.
# ``acquire_sharepoint_token`` strips and lower-cases ``host`` itself before
# matching, so the pattern is written in lower-case form.
_SHAREPOINT_HOST_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.sharepoint\.(?:com|us|de|cn)$")


async def acquire_sharepoint_token(integration_id: str, host: str) -> str | None:
    """Exchange the integration's delegated refresh token for a SharePoint token.

    Microsoft stores Teams meeting transcripts embedded in the recording, and
    the only delegated way to extract the text for a meeting you didn't organize
    is the SharePoint Stream media endpoint
    (``https://{host}/_api/v2.1/drives/{driveId}/items/{itemId}/media/transcripts``).
    That endpoint lives on the SharePoint host, so it needs an access token whose
    audience is ``https://{host}`` rather than Microsoft Graph.

    Azure AD refresh tokens are not resource-bound, so we redeem the existing
    delegated refresh token for a SharePoint-scoped access token. This requires
    the app registration to have an Office 365 SharePoint Online delegated
    permission (e.g. ``AllSites.Read``) consented. Returns ``None`` (degrading
    gracefully) when prerequisites are missing or the exchange fails. Tokens are
    cached in Redis per (integration, host) until shortly before they expire.
    """
    from app.core.database import async_session
    from app.core.redis import redis_client

    host = (host or "").strip().lower()
    if not _SHAREPOINT_HOST_RE.match(host):
        return None

    # *integration_id* is the token holder's reference.
    async with async_session() as fresh_db:
        integ = await load_token_holder(fresh_db, integration_id)

    if not integ or integ.provider != "microsoft":
        return None
    if not integ.client_id_enc or not integ.refresh_token_enc:
        return None

    cache_key = f"ms_sp_token:{integration_id}:{host}"
    redis = None
    try:
        redis = await redis_client()
        cached = await redis.get(cache_key)
        if cached:
            return cached.decode() if isinstance(cached, bytes) else cached
    except Exception:
        redis = None

    client_id = decrypt_value(integ.client_id_enc)  # type: ignore[arg-type]  # guarded by caller
    try:
        client_secret = (await reveal_field(integration_of(integ), "client_secret_enc")) or ""
    except SecretUnavailableError:
        return None
    refresh_token = decrypt_value(integ.refresh_token_enc)  # type: ignore[arg-type]  # guarded by caller

    tenant_id = ""
    if integ.extra_config_enc:
        with contextlib.suppress(Exception):
            extra = await _reveal_extra(integ)
            tenant_id = (extra.get("tenant_id") or "").strip()
    tenant_segment = tenant_id or "common"
    token_url = f"https://login.microsoftonline.com/{tenant_segment}/oauth2/v2.0/token"

    payload = {
        "grant_type": "refresh_token",
        "refresh_token": refresh_token,
        "client_id": client_id,
        "client_secret": client_secret,
        # ``.default`` requests every statically-consented permission for the
        # SharePoint resource and must be sent on its own — Azure AD v2 rejects
        # combining ``/.default`` with other scopes, and ``offline_access`` is
        # redundant on a refresh-token redemption (a rotated refresh token is
        # still returned when the original grant included it).
        "scope": f"https://{host}/.default",
    }
    try:
        async with egress_client() as client:
            resp = await client.post(
                token_url,
                data=payload,
                headers={"Accept": "application/json"},
                timeout=30,
            )
            resp.raise_for_status()
            tokens = resp.json()
    except httpx.HTTPStatusError as e:
        body = ""
        with contextlib.suppress(Exception):
            body = e.response.text[:TRUNCATE_SNIPPET]
        logger.warning(
            "Microsoft SharePoint token exchange failed for '%s' (host=%s): %s | body: %s",
            integ.name,
            host,
            format_exception_message(e),
            body,
        )
        return None
    except Exception as e:
        logger.warning(
            "Microsoft SharePoint token exchange failed for '%s' (host=%s): %s",
            integ.name,
            host,
            format_exception_message(e),
        )
        return None

    access = tokens.get("access_token")
    if not access:
        return None
    # Rotate the stored refresh token if Azure AD issued a new one.
    new_refresh = tokens.get("refresh_token")
    if new_refresh:
        with contextlib.suppress(Exception):
            async with async_session() as upd_db:
                fresh = await load_token_holder(upd_db, integration_id)
                if fresh:
                    fresh.refresh_token_enc = encrypt_value(new_refresh)
                    await upd_db.commit()
    expires_in = int(tokens.get("expires_in") or 3600)
    if redis is not None:
        with contextlib.suppress(Exception):
            await redis.set(cache_key, access, ex=max(60, expires_in - 60))
    return access


def sharepoint_token_fn(
    integration_id: str,
) -> Callable[[str], Awaitable[str | None]]:
    """Create a SharePoint token callback (host -> token) for an integration."""

    async def _sp_token(host: str) -> str | None:
        return await acquire_sharepoint_token(integration_id, host)

    return _sp_token


# Audiences a delegated Microsoft Defender XDR / Sentinel / Purview integration
# may request a token for. Restricting to this allowlist means the per-audience
# acquirer can never be coaxed into minting a token for an arbitrary resource.
_DELEGATED_SCOPES = frozenset(
    {
        # Defender XDR
        "https://graph.microsoft.com/.default",
        "https://api.securitycenter.microsoft.com/.default",
        # Sentinel
        "https://management.azure.com/.default",
        "https://api.loganalytics.io/.default",
        # Purview (Graph audience shared above + the Data Map governance audience)
        "https://purview.azure.net/.default",
    }
)


async def acquire_delegated_token(integration_id: str, scope: str) -> str | None:
    """Redeem a delegated integration's refresh token for a per-audience token.

    Microsoft Defender XDR, Microsoft Sentinel, and Microsoft Purview each span
    two API audiences (Graph + Defender for Endpoint; Azure Resource Manager +
    Log Analytics; and Graph + the Purview Data Map ``https://purview.azure.net``
    respectively). A delegated OAuth access token is bound to a single resource,
    so we keep the long-lived refresh token (multi-resource by design when the
    grant included ``offline_access``) and redeem it on demand for whichever
    ``scope`` a tool needs — exactly the pattern used for SharePoint media tokens.

    ``scope`` must be one of :data:`_DELEGATED_SCOPES` (a single resource's
    ``/.default``). Tokens are cached in Redis per (integration, scope) until
    shortly before they expire, and a rotated refresh token is persisted.
    Returns ``None`` (degrading gracefully) when prerequisites are missing or
    the exchange fails.
    """
    from app.core.database import async_session
    from app.core.redis import redis_client

    if scope not in _DELEGATED_SCOPES:
        logger.warning("Refusing to acquire delegated token for unknown scope: %s", scope)
        return None

    # *integration_id* is the token holder's reference.
    async with async_session() as fresh_db:
        integ = await load_token_holder(fresh_db, integration_id)

    if not integ or integ.provider not in ("defender", "sentinel", "purview"):
        return None
    if not integ.client_id_enc or not integ.refresh_token_enc:
        return None

    cache_key = _delegated_cache_key(integration_id, scope)
    failure_key = entra_token_errors.delegated_key(integration_id, scope)
    redis = None
    try:
        redis = await redis_client()
        cached = await redis.get(cache_key)
        if cached:
            return cached.decode() if isinstance(cached, bytes) else cached
    except Exception:
        redis = None

    client_id = decrypt_value(integ.client_id_enc)  # type: ignore[arg-type]  # guarded by caller
    try:
        client_secret = (await reveal_field(integration_of(integ), "client_secret_enc")) or ""
    except SecretUnavailableError:
        return None
    refresh_token = decrypt_value(integ.refresh_token_enc)  # type: ignore[arg-type]  # guarded by caller

    tenant_id = ""
    if integ.extra_config_enc:
        try:
            extra = await _reveal_extra(integ)
            tenant_id = (extra.get("tenant_id") or "").strip()
        except Exception as exc:
            # A decryption failure (corrupted ciphertext / rotated key) must not
            # silently fall back to the /common/ tenant endpoint — that hides the
            # real cause behind a later, confusing token-exchange error (the same
            # regression class fixed in _get_token). Surface it and bail.
            logger.warning(
                "Failed to decrypt extra_config for '%s' (%s) while resolving the "
                "tenant for delegated token exchange: %s",
                integ.name,
                integ.provider,
                format_exception_message(exc),
            )
            return None
    tenant_segment = tenant_id or "common"
    token_url = f"https://login.microsoftonline.com/{tenant_segment}/oauth2/v2.0/token"

    payload = {
        "grant_type": "refresh_token",
        "refresh_token": refresh_token,
        "client_id": client_id,
        "client_secret": client_secret,
        # ``/.default`` requests every statically-consented permission for the
        # target resource and must be sent on its own — Azure AD v2 rejects
        # combining ``/.default`` with other scopes, and ``offline_access`` is
        # redundant on a refresh-token redemption (a rotated refresh token is
        # still returned when the original grant included it).
        "scope": scope,
    }
    try:
        async with egress_client() as client:
            resp = await client.post(
                token_url,
                data=payload,
                headers={"Accept": "application/json"},
                timeout=30,
            )
            resp.raise_for_status()
            tokens = resp.json()
    except httpx.HTTPStatusError as e:
        body = ""
        with contextlib.suppress(Exception):
            body = e.response.text[:TRUNCATE_SNIPPET]
        logger.warning(
            "Azure delegated token exchange failed for '%s' (scope=%s): %s | body: %s",
            integ.name,
            scope,
            format_exception_message(e),
            body,
        )
        # Kept for the tool that asked (#2386): a missing admin consent on this
        # audience is not fixed by re-authorizing, an expired refresh token is.
        entra_token_errors.remember(failure_key, entra_token_errors.classify(e.response.status_code, body))
        return None
    except Exception as e:
        logger.warning(
            "Azure delegated token exchange failed for '%s' (scope=%s): %s",
            integ.name,
            scope,
            format_exception_message(e),
        )
        return None

    access = tokens.get("access_token")
    if not access:
        return None
    # Rotate the stored refresh token if Azure AD issued a new one.
    new_refresh = tokens.get("refresh_token")
    if new_refresh:
        with contextlib.suppress(Exception):
            async with async_session() as upd_db:
                fresh = await load_token_holder(upd_db, integration_id)
                if fresh:
                    fresh.refresh_token_enc = encrypt_value(new_refresh)
                    await upd_db.commit()
    expires_in = int(tokens.get("expires_in") or 3600)
    entra_token_errors.remember(failure_key, None)
    if redis is not None:
        with contextlib.suppress(Exception):
            await redis.set(cache_key, access, ex=max(60, expires_in - 60))
    return access


def _delegated_cache_key(holder: str, scope: str) -> str:
    """The Redis key of a delegated per-audience token of *holder*."""
    return f"azure_deleg_token:{holder}:{scope}"


async def forget_delegated_tokens(holder: str, scopes: Iterable[str] | None = None) -> None:
    """Drop the cached per-audience delegated tokens of *holder* (#2386).

    Called when the grant behind them changed (an OAuth callback, a credential
    update) or when an API refused one: a token minted before an admin consent
    would otherwise be served for up to an hour after it. Reads no credential.
    """
    from app.core.redis import redis_client

    keys = [_delegated_cache_key(holder, s) for s in (scopes or _DELEGATED_SCOPES)]
    for scope in scopes or _DELEGATED_SCOPES:
        entra_token_errors.remember(entra_token_errors.delegated_key(holder, scope), None)
    with contextlib.suppress(Exception):
        redis = await redis_client()
        await redis.delete(*keys)


class DelegatedTokenFn:
    """A per-audience delegated token callback (scope -> token).

    Passed to the Defender / Sentinel / Purview tool builders as
    ``token_acquirer`` when the integration authenticates via delegated OAuth,
    so each tool can obtain a token for whichever Microsoft audience it targets.
    ``failure(scope)`` says why the last redemption for *scope* failed and
    ``forget(scope)`` drops its cached token (#2386).
    """

    def __init__(self, holder: str) -> None:
        self._holder = holder

    async def __call__(self, scope: str) -> str | None:
        return await acquire_delegated_token(self._holder, scope)

    def failure(self, scope: str) -> entra_token_errors.EntraTokenFailure | None:
        return entra_token_errors.recall(entra_token_errors.delegated_key(self._holder, scope))

    async def forget(self, scope: str) -> None:
        await forget_delegated_tokens(self._holder, [scope])


async def redeem_delegated_audience(
    holder: str, scope: str
) -> tuple[str | None, entra_token_errors.EntraTokenFailure | None]:
    """Redeem a fresh delegated token for one audience, for a connection test.

    The cached token is dropped first, so the answer is Entra's verdict on the
    grant as it stands now (an admin consent given since is seen at once);
    the second value is why it refused, when it did (#2386). The caller has
    already gated the tester on the integration (test_integration).
    """
    await forget_delegated_tokens(holder, [scope])
    access = await acquire_delegated_token(holder, scope)
    failure = None if access else entra_token_errors.recall(entra_token_errors.delegated_key(holder, scope))
    return access, failure


def delegated_token_fn(
    integration_id: str,
) -> Callable[[str], Awaitable[str | None]]:
    """Create a per-audience delegated token callback (scope -> token)."""
    return DelegatedTokenFn(integration_id)
