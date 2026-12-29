# SPDX-License-Identifier: Apache-2.0

"""The Wiz client: the endpoint, the login, one GraphQL call and its cursor, for the tools, the inventory and the signals.

:class:`_Graph` is the session of the background reads (the inventory, the signals); an agent tool makes one call and
keeps its own words for an error.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any

import httpx

from app.core.egress import egress_client
from app.core.utils import format_exception_message
from app.integrations.http import (
    TRANSIENT_RETRY_STATUSES,
    app_token_cache_key,
    get_cached_app_token,
    parse_compound_token,
    safe_request,
    set_cached_app_token,
)

logger = logging.getLogger(__name__)

WIZ = "wiz"
LABEL = "Wiz"
#: What the service account needs, named in the error when Wiz refuses.
REQUIRED_SCOPES = "a service account with the read:resources and read:projects scopes"

# Wiz tenants authenticate against one of two identity providers. Cognito is
# the current default for commercial tenants; Auth0 is the legacy IdP. Each
# has its own token endpoint AND audience value, so the exchange tries them
# in order until one succeeds.
_TOKEN_ENDPOINTS: tuple[tuple[str, str], ...] = (
    ("https://auth.app.wiz.io/oauth/token", "wiz-api"),
    ("https://auth.wiz.io/oauth/token", "beyond-api"),
)

VULN_FINDINGS_QUERY = """
query CopilotVulnerabilityFindings(
  $first: Int
  $after: String
  $filterBy: VulnerabilityFindingFilters
) {
  vulnerabilityFindings(first: $first, after: $after, filterBy: $filterBy) {
    nodes {
      id
      name
      CVEDescription
      CVSSSeverity
      vendorSeverity
      score
      exploitabilityScore
      hasExploit
      hasCisaKevExploit
      status
      detectionMethod
      detailedName
      version
      fixedVersion
      firstDetectedAt
      lastDetectedAt
      vulnerableAsset {
        ... on VulnerableAssetBase {
          id
          type
          name
          cloudPlatform
          subscriptionExternalId
          region
        }
      }
    }
    pageInfo { hasNextPage endCursor }
  }
}
"""


def resolve_api_endpoint(api_endpoint_url: str) -> str:
    """Normalise a tenant-specific Wiz API endpoint URL.

    Accepts the value shown in the Wiz portal under Profile > User Settings >
    API Endpoint URL (``https://api.REGION.app.wiz.io``). A trailing
    ``/graphql`` path or slash is stripped (the GraphQL path is appended at
    request time), a raw ``http://`` URL is upgraded to ``https://`` (requests
    carry the bearer token and must never travel in cleartext), and a bare
    host gains the scheme. There is NO default - the endpoint is
    tenant-specific, so an empty value stays empty and surfaces a clear
    call-time configuration error.
    """
    value = (api_endpoint_url or "").strip()
    if not value:
        return ""
    lowered = value.lower()
    if lowered.startswith("http://"):
        logger.warning(
            "Wiz API endpoint URL was supplied over http://; upgrading to "
            "https:// so the bearer token is not sent in cleartext."
        )
        value = "https://" + value[len("http://") :]
    elif not lowered.startswith("https://"):
        value = "https://" + value
    value = value.rstrip("/")
    if value.lower().endswith("/graphql"):
        value = value[: -len("/graphql")]
    return value.rstrip("/")


async def request_access_token(client_id: str, client_secret: str) -> tuple[str | None, int]:
    """Exchange service-account credentials for a short-lived bearer token.

    Tries the Cognito token endpoint (audience ``wiz-api``) first and falls
    back to the legacy Auth0 endpoint (audience ``beyond-api``). Returns
    ``(access_token, expires_in_seconds)`` on success, or ``(None, 0)`` on
    failure. The token endpoints take no prior authentication.
    """
    if not (client_id and client_secret):
        return None, 0
    last_error = ""
    for token_url, audience in _TOKEN_ENDPOINTS:
        try:
            async with egress_client(timeout=20) as client:
                resp = await client.post(
                    token_url,
                    data={
                        "grant_type": "client_credentials",
                        "client_id": client_id,
                        "client_secret": client_secret,
                        "audience": audience,
                    },
                    headers={
                        "Content-Type": "application/x-www-form-urlencoded",
                        "Accept": "application/json",
                    },
                )
                if resp.is_success:
                    try:
                        data = resp.json()
                    except ValueError:
                        logger.warning(
                            "Wiz token response was not valid JSON (status %s)",
                            resp.status_code,
                        )
                        continue
                    if not isinstance(data, dict):
                        continue
                    token = data.get("access_token")
                    if not token or not isinstance(token, str):
                        logger.warning("Wiz token response contained no token")
                        continue
                    # ``expires_in`` is in seconds when present (Wiz tokens
                    # live ~24 h). Default to a conservative 50 minutes so a
                    # token is never cached past its true lifetime; the shared
                    # cache applies its own expiry skew.
                    expires_in = data.get("expires_in")
                    ttl = expires_in if isinstance(expires_in, int) and expires_in > 0 else 3000
                    return token, ttl
                last_error = f"{resp.status_code}: {resp.text[:200]}"
        except httpx.HTTPError as exc:
            last_error = format_exception_message(exc)
    if last_error:
        logger.warning("Wiz token request failed (%s)", last_error)
    return None, 0


def split_token(token: str) -> tuple[str, str, str]:
    """The API endpoint, the client id and the client secret of ``api_endpoint_url||client_id||client_secret``."""
    endpoint, client_id, client_secret = (part.strip() for part in parse_compound_token(token, 3, greedy_last=True))
    return resolve_api_endpoint(endpoint), client_id, client_secret


async def bearer_token(endpoint: str, client_id: str, client_secret: str) -> str | None:
    """The bearer token of a service account, from the shared cache while it lives, else a new one."""
    key = app_token_cache_key("wiz", endpoint, client_id, client_secret)
    cached = get_cached_app_token(key)
    if cached:
        return cached
    access, ttl = await request_access_token(client_id, client_secret)
    if access:
        set_cached_app_token(key, access, ttl)
    return access


def graphql_url(endpoint: str) -> str:
    """The one URL of the API: every call is a POST to it."""
    return f"{endpoint}/graphql"


def build_wiz_headers(bearer: str) -> dict[str, str]:
    """The one header builder, shared with the connectivity test."""
    return {"Authorization": f"Bearer {bearer}", "Content-Type": "application/json"}


async def post(
    client: httpx.AsyncClient,
    endpoint: str,
    bearer: str,
    query: str,
    variables: dict[str, Any],
    action: str,
    *,
    accept: str = "",
    retry: bool = False,
    refusals: bool = False,
) -> tuple[httpx.Response | None, str | None]:
    """One GraphQL call: ``(response, error)``; its body is the caller's to check.

    *accept*: the ``Accept`` header, none by default. *retry*: a transient 5xx is retried, for a query alone (a
    mutation may have landed). *refusals*: a 401 or 403 is answered as a response, for the caller to word.
    """
    kwargs: dict[str, Any] = {"headers": build_wiz_headers(bearer)}
    if accept:
        kwargs["headers"]["Accept"] = accept
    if retry:
        kwargs["retry_statuses"] = TRANSIENT_RETRY_STATUSES
    if refusals:
        kwargs["expected_statuses"] = {401, 403}
    body = {"query": query, "variables": variables}
    return await safe_request(client, "post", graphql_url(endpoint), LABEL, action, json=body, **kwargs)


def next_cursor(page_info: Mapping[str, Any]) -> Any:
    """The cursor of the page after the one whose ``pageInfo`` this is, ``None`` on the last."""
    return page_info.get("endCursor") if page_info.get("hasNextPage") else None


def missing_scope_message(status: int) -> str:
    return f"{LABEL} refused the read (HTTP {status}): the connected integration needs {REQUIRED_SCOPES}"


class _Graph:
    """One Wiz GraphQL session: the tenant endpoint, the bearer token and the client (a test passes its own)."""

    def __init__(self, token: str, client: Any = None) -> None:
        self.endpoint, self.client_id, self.client_secret = split_token(token)
        self._given = client
        self._own: Any = None
        self.client: Any = None
        self.bearer = ""

    def configured(self) -> bool:
        return bool(self.endpoint and self.client_id and self.client_secret)

    async def __aenter__(self) -> _Graph:
        if self._given is not None:
            self.client = self._given
        else:
            self._own = egress_client(timeout=60)
            self.client = await self._own.__aenter__()
        return self

    async def __aexit__(self, *exc: Any) -> None:
        if self._own is not None:
            await self._own.__aexit__(*exc)

    async def _bearer(self) -> str:
        if not self.bearer:
            self.bearer = await bearer_token(self.endpoint, self.client_id, self.client_secret) or ""
        return self.bearer

    async def query(self, query: str, variables: dict[str, Any]) -> tuple[dict[str, Any], str]:
        """POST one GraphQL query: ``(data, "")`` or ``({}, the error)``, a refusal worded with the scopes."""
        bearer = await self._bearer()
        if not bearer:
            return {}, f"{LABEL}: authentication failed, check the service account client id and secret"
        # The shared retry: a 429 (about 3 requests per second per service account) and a
        # 502/503/504 are retried with jitter; a GraphQL query is a read, safe to repeat.
        resp, err = await post(
            self.client, self.endpoint, bearer, query, variables, "read the Wiz inventory", retry=True, refusals=True
        )
        if resp is not None and resp.status_code in (401, 403):
            return {}, missing_scope_message(resp.status_code)
        if err or resp is None:
            return {}, err or f"{WIZ}: no answer"
        try:
            body = resp.json()
        except ValueError:
            return {}, f"{WIZ}: the API endpoint did not answer GraphQL"
        errors = body.get("errors") if isinstance(body, dict) else None
        if errors:
            first = errors[0] if isinstance(errors, list) and errors else {}
            message = str((first.get("message") if isinstance(first, dict) else first) or "").strip()[:200]
            if "permission" in message.lower() or "unauthorized" in message.lower():
                return {}, f"{missing_scope_message(403)} ({message})"
            return {}, f"{WIZ}: {message or 'GraphQL error'}"
        data = body.get("data") if isinstance(body, dict) else None
        if not isinstance(data, dict):
            return {}, f"{WIZ}: no GraphQL data in the answer"
        return data, ""

    async def page(
        self, query: str, variables: dict[str, Any], field: str, after: str | None
    ) -> tuple[dict[str, Any], str | None, str]:
        """The page of the connection *field* that follows the cursor *after* (``None``: the first).

        ``(connection, next cursor, "")``, the cursor ``None`` on the last page, or ``({}, None, the error)``.
        """
        data, err = await self.query(query, {**variables, "after": after} if after else variables)
        if err:
            return {}, None, err
        connection = data.get(field) or {}
        return connection, next_cursor(connection.get("pageInfo") or {}), ""
