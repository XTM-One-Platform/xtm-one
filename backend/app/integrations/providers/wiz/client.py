# SPDX-License-Identifier: Apache-2.0

"""The Wiz client: the tenant endpoint, the login and the GraphQL session, for the agent tools, the inventory and the signals."""

from __future__ import annotations

import logging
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


def missing_scope_message(status: int) -> str:
    return f"{LABEL} refused the read (HTTP {status}): the connected integration needs {REQUIRED_SCOPES}"


class _Graph:
    """One Wiz GraphQL session: the tenant endpoint, the bearer token and the client (a test passes its own)."""

    def __init__(self, token: str, client: Any = None) -> None:
        endpoint, self.client_id, self.client_secret = (
            part.strip() for part in parse_compound_token(token, 3, greedy_last=True)
        )
        self.endpoint = resolve_api_endpoint(endpoint)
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
        if self.bearer:
            return self.bearer
        key = app_token_cache_key("wiz", self.endpoint, self.client_id, self.client_secret)
        cached = get_cached_app_token(key)
        if cached:
            self.bearer = cached
            return cached
        access, ttl = await request_access_token(self.client_id, self.client_secret)
        if access:
            set_cached_app_token(key, access, ttl)
            self.bearer = access
        return self.bearer

    async def query(self, query: str, variables: dict[str, Any]) -> tuple[dict[str, Any], str]:
        """POST one GraphQL query: ``(data, "")`` or ``({}, the error)``, a refusal worded with the scopes."""
        bearer = await self._bearer()
        if not bearer:
            return {}, f"{LABEL}: authentication failed, check the service account client id and secret"
        # The shared retry: a 429 (about 3 requests per second per service account) and a
        # 502/503/504 are retried with jitter; a GraphQL query is a read, safe to repeat.
        resp, err = await safe_request(
            self.client,
            "post",
            f"{self.endpoint}/graphql",
            LABEL,
            "read the Wiz inventory",
            json={"query": query, "variables": variables},
            headers={"Authorization": f"Bearer {bearer}", "Content-Type": "application/json"},
            expected_statuses={401, 403},
            retry_statuses=TRANSIENT_RETRY_STATUSES,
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
