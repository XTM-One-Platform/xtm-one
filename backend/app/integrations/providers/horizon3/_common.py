# SPDX-License-Identifier: Apache-2.0

"""The Horizon3 NodeZero API client: gateways, the one-hour token, GraphQL calls, and what is never shown.

An API key is exchanged on ``POST /v1/auth`` for a JWT valid one hour, sent as a bearer token to the
single ``POST /v1/graphql`` endpoint of the account's region. The API answers HTTP 200 with an ``errors``
list for most failures, and ``{"message": "The incoming token has expired"}`` for an expired token: the
client then logs in again once and sends the same request, which the API had refused before running it.

A credential NodeZero captured comes back masked. The masked value is still not asked for, stored or
shown: :data:`SECRET_FIELDS` never enters a query of ours, a query an agent wrote that names one is
refused, and :func:`clean` drops them from any answer.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from typing import Any

import httpx

from app.core.egress import egress_client
from app.core.failures import failure
from app.core.redaction import redact_secrets
from app.core.utils import format_exception_message
from app.integrations.http import (
    TRANSIENT_RETRY_STATUSES,
    app_token_cache_key,
    drop_cached_app_token,
    get_cached_app_token,
    parse_compound_token,
    safe_request,
    set_cached_app_token,
)

logger = logging.getLogger(__name__)

PROVIDER = "Horizon3 NodeZero"
SOURCE = "integration:horizon3"

#: The gateway of each region, as the vendor documents them.
GATEWAYS: dict[str, str] = {
    "us": "https://api.gateway.horizon3ai.com/v1",
    "eu": "https://api.gateway.horizon3ai.eu/v1",
    "au": "https://api.gateway.horizon3ai.au/v1",
}
DEFAULT_REGION = "us"

#: The JWT lives one hour; it is kept 55 minutes so a call never carries one about to expire.
_TOKEN_TTL = 3300
_TIMEOUT = 60
MAX_PAGE_SIZE = 100

#: Fields holding a captured secret, a proof that may quote one, or a link that needs no login.
SECRET_FIELDS: frozenset[str] = frozenset(
    {
        "api_key",
        "api_secret_key",
        "api_session_token",
        "cleartext",
        "command_outputs",
        "enumeration_outputs",
        "hash",
        "left_right_outputs",
        "nodezero_script_url",
        "passwords_to_spray",
        "presigned_url",
    }
)

#: The HTTP-style status the API writes in an error message, when it is its own failure.
_SERVER_ERROR = re.compile(r"\[5\d\d\]")

_AUTH_ERROR = (
    "Error: Failed to authenticate with Horizon3 NodeZero. Check the API key (NodeZero Portal > Settings > "
    "API Keys) and that the region is the one of the account's portal (us, eu or au)."
)
_NOT_CONFIGURED = (
    "Error: Horizon3 NodeZero credentials are not configured. Enter the API key in the API Key field and the "
    "region of the portal (us, eu or au) in extra config."
)


@dataclass(frozen=True)
class GqlResult:
    """One GraphQL call: its ``data``, or the error that explains its absence."""

    data: dict[str, Any] | None = None
    error: str | None = None
    #: The request may have been applied although no answer came back (a timeout, a gateway 5xx).
    unknown: bool = False


def gateway(region: str) -> str:
    """The API root of *region*; an unknown one is refused by :func:`region_error`, never guessed."""
    return GATEWAYS[(region or "").strip().lower() or DEFAULT_REGION]


def region_error(region: str) -> str | None:
    """Why *region* names no NodeZero gateway, ``None`` when it does."""
    value = (region or "").strip().lower() or DEFAULT_REGION
    return None if value in GATEWAYS else f"Error: region must be one of {', '.join(GATEWAYS)} (got {value})."


def clean(value: Any) -> Any:
    """*value* without the fields of :data:`SECRET_FIELDS`, the empty ones, nor a credential-shaped text."""
    if isinstance(value, dict):
        kept = {k: clean(v) for k, v in value.items() if k not in SECRET_FIELDS}
        return {k: v for k, v in kept.items() if v not in (None, "", [], {})}
    if isinstance(value, list):
        return [clean(v) for v in value]
    return redact_secrets(value) if isinstance(value, str) else value


def errors_text(errors: Any) -> str:
    """The messages of a GraphQL ``errors`` list, without repeating what the request carried."""
    rows = errors if isinstance(errors, list) else [errors]
    messages = [str(e.get("message") if isinstance(e, dict) else e or "").strip() for e in rows]
    return redact_secrets("; ".join(dict.fromkeys(m for m in messages if m))[:600]) or "unknown error"


async def request_token(region: str, api_key: str) -> tuple[str | None, str]:
    """Exchange the API key for a JWT: ``(token, error)``. The key never reaches a log or the error."""
    try:
        async with egress_client(timeout=20) as client:
            resp = await client.post(f"{gateway(region)}/auth", json={"key": api_key})
    except httpx.HTTPError as exc:
        return None, failure(f"unreachable ({format_exception_message(exc)})", exc)
    if resp.status_code in (401, 403):
        return None, f"HTTP {resp.status_code}: the API key was refused"
    if not resp.is_success:
        return None, failure(f"HTTP {resp.status_code}", resp.status_code)
    try:
        body = resp.json()
    except ValueError:
        return None, "the login answered a non-JSON body"
    token = body.get("token") if isinstance(body, dict) else None
    return (token, "") if isinstance(token, str) and token else (None, "the login answered no token")


def _token_refused(status: int, body: Any) -> bool:
    """Whether the API refused the JWT itself, before running anything."""
    if status == 401:
        return True
    if not isinstance(body, dict) or body.get("data"):
        return False
    return "token has expired" in str(body.get("message") or "").lower()


class NodeZeroClient:
    """GraphQL calls of one NodeZero account, from its compound ``region||api_key``."""

    def __init__(self, token: str) -> None:
        region, api_key = (p.strip() for p in parse_compound_token(token or "", 2, greedy_last=True))
        self.region = region.lower() or DEFAULT_REGION
        self._api_key = api_key
        self._cache_key = app_token_cache_key("horizon3", self.region, api_key)

    def missing(self) -> str | None:
        """The configuration error of this account, ``None`` when it can be called."""
        return region_error(self.region) or (None if self._api_key else _NOT_CONFIGURED)

    async def _jwt(self) -> str | None:
        if cached := get_cached_app_token(self._cache_key):
            return cached
        jwt, err = await request_token(self.region, self._api_key)
        if jwt:
            set_cached_app_token(self._cache_key, jwt, _TOKEN_TTL)
        else:
            logger.warning("Horizon3 NodeZero login failed (%s)", err)
        return jwt

    async def call(
        self, document: str, variables: dict[str, Any] | None, action: str, *, write: bool = False
    ) -> GqlResult:
        """Send one document. A read retries a transient 5xx; a write is never sent twice once it may have run."""
        if err := self.missing():
            return GqlResult(error=err)
        for attempt in range(2):
            jwt = await self._jwt()
            if not jwt:
                return GqlResult(error=_AUTH_ERROR)
            async with egress_client(timeout=_TIMEOUT) as client:
                resp, err = await safe_request(
                    client,
                    "post",
                    f"{gateway(self.region)}/graphql",
                    PROVIDER,
                    action,
                    expected_statuses={401},
                    retry_statuses=None if write else TRANSIENT_RETRY_STATUSES,
                    headers={"Authorization": f"Bearer {jwt}", "Accept": "application/json"},
                    json={"query": document, "variables": variables or {}},
                )
            if resp is None:
                return GqlResult(error=err or f"Error: {PROVIDER} {action} returned no response.", unknown=write)
            try:
                body = resp.json()
            except ValueError:
                body = None
            if _token_refused(resp.status_code, body):
                drop_cached_app_token(self._cache_key)
                if attempt == 0:
                    continue
                return GqlResult(error=_AUTH_ERROR)
            if err:
                return GqlResult(error=err, unknown=write and resp.status_code >= 500)
            if not isinstance(body, dict):
                return GqlResult(error=f"Error: {PROVIDER} {action} answered a non-JSON body.", unknown=write)
            if body.get("errors"):
                # A partial answer is no answer: a list cut by an error must never read as the whole one.
                message = errors_text(body["errors"])
                return GqlResult(
                    error=f"Error: {PROVIDER} could not {action}: {message}",
                    unknown=write and bool(_SERVER_ERROR.search(message)),
                )
            data = body.get("data")
            if not isinstance(data, dict):
                return GqlResult(error=f"Error: {PROVIDER} {action} answered no data.", unknown=write)
            return GqlResult(data=data)
        return GqlResult(error=_AUTH_ERROR)


def page_size(count: Any, default: int = 25) -> int:
    """*count* as a page size the API accepts."""
    try:
        value = int(count)
    except (TypeError, ValueError):
        value = default
    return max(1, min(value, MAX_PAGE_SIZE))


def page_number(page: Any) -> int:
    """*page* as a 1-based page number."""
    try:
        return max(1, int(page))
    except (TypeError, ValueError):
        return 1


def csv(value: Any) -> list[str]:
    """A comma list as its trimmed, distinct values."""
    raw = value if isinstance(value, list) else str(value or "").split(",")
    return list(dict.fromkeys(v for item in raw if (v := str(item).strip())))


def show(value: Any) -> str:
    """One answer as compact JSON, cleaned (:func:`clean`)."""
    return json.dumps(clean(value), ensure_ascii=False, default=str)
