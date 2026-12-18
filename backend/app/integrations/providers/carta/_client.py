# SPDX-License-Identifier: Apache-2.0

"""Carta REST client: credential, environment hosts, bearer, pacing.

Carta's API Platform authenticates a company's own app with OAuth 2.0
client credentials: the client id and client secret of the app created in
Carta (company settings > API access) are sent as HTTP Basic to
``POST https://login.app.carta.com/o/access_token/`` with
``grant_type=CLIENT_CREDENTIALS`` and the space-separated scopes, and Carta
answers a bearer with its lifetime (``expires_in``, a string). The bearer is
cached under a hash of the credential until shortly before it expires and
minted again once on a 401. The playground environment has its own hosts.

The Issuer API lives under ``https://api.carta.com/v1alpha1``; lists page with
``pageSize`` / ``pageToken`` and answer ``nextPageToken``. Reads retry a
transient 5xx; writes are never retried.

The dispatcher (``integration_tools._get_token``) hands the builder the
compound ``environment||client_id||scopes||client_secret``, the secret last
and parsed greedily so a secret holding ``||`` still round-trips.
"""

from __future__ import annotations

import base64
import json
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote, urlencode

from app.core.egress import egress_client
from app.integrations.http import (
    PLATFORM_USER_AGENT,
    TRANSIENT_RETRY_STATUSES,
    RateLimiter,
    app_token_cache_key,
    get_cached_app_token,
    get_shared_rate_limiter,
    parse_compound_token,
    safe_request,
    set_cached_app_token,
)

PROVIDER = "Carta"
SOURCE = "integration:carta"

#: (API host, sign-in host) of each Carta environment.
ENVIRONMENTS: dict[str, tuple[str, str]] = {
    "production": ("api.carta.com", "login.app.carta.com"),
    "playground": ("api.playground.carta.team", "login.playground.carta.team"),
}
DEFAULT_ENVIRONMENT = "production"
#: The Issuer API scopes a cap table reader needs (Carta's client credentials guide).
DEFAULT_SCOPES = "read_issuer_info read_issuer_securities"
API_PREFIX = "/v1alpha1"

_TIMEOUT = 60
#: Carta answers X-RateLimit-Remaining-Minute; a bucket of 2 a second (burst 6,
#: 3 in flight) keeps an agent well under the documented per-minute budget.
_RATE_PER_SECOND = 2.0
_BURST = 6.0
_MAX_CONCURRENCY = 3
#: Bearer lifetime when ``expires_in`` cannot be read (Carta: one hour).
_TOKEN_SECONDS = 3600


@dataclass(frozen=True)
class CartaCredentials:
    """One integration's credential, as the compound token carries it."""

    environment: str
    client_id: str
    scopes: str
    client_secret: str

    def missing(self) -> list[str]:
        """The parts the credential lacks, named for the integration form."""
        parts = (("client ID", self.client_id), ("client secret", self.client_secret))
        return [label for label, value in parts if not value]

    @property
    def api_base(self) -> str:
        return f"https://{ENVIRONMENTS[self.environment][0]}{API_PREFIX}"

    @property
    def token_url(self) -> str:
        return f"https://{ENVIRONMENTS[self.environment][1]}/o/access_token/"


def _environment(value: str) -> str:
    env = (value or "").strip().lower()
    return env if env in ENVIRONMENTS else DEFAULT_ENVIRONMENT


def _scopes(value: str) -> str:
    """Scopes as Carta wants them: space-separated, commas accepted on input."""
    words = (value or "").replace(",", " ").split()
    return " ".join(words) if words else DEFAULT_SCOPES


def build_carta_token(environment: str, client_id: str, scopes: str, client_secret: str) -> str:
    """The compound token, the one shape ``_get_token`` and the tests build."""
    return "||".join(
        (_environment(environment), (client_id or "").strip(), _scopes(scopes), (client_secret or "").strip())
    )


def parse_carta_token(token: str) -> CartaCredentials:
    """Split ``environment||client_id||scopes||client_secret``."""
    environment, client_id, scopes, client_secret = parse_compound_token(token or "", 4, greedy_last=True)
    return CartaCredentials(
        environment=_environment(environment),
        client_id=client_id.strip(),
        scopes=_scopes(scopes),
        client_secret=client_secret.strip(),
    )


def token_from_config(secret: str | None, extra: dict[str, Any] | None) -> str:
    """The compound token from what the integration stores.

    The client secret is the API key column (encrypted); the environment, the
    client id and the scopes live in extra_config. Shared by ``_get_token``
    and Test Connection.
    """
    values = extra if isinstance(extra, dict) else {}

    def _text(name: str) -> str:
        value = values.get(name)
        return value.strip() if isinstance(value, str) else ""

    return build_carta_token(_text("environment"), _text("client_id"), _text("scopes"), secret or "")


def seg(value: Any) -> str:
    """One path segment, encoded."""
    return quote(str(value).strip(), safe="")


@dataclass
class CartaResponse:
    """A successful answer: its parsed body (or None when empty)."""

    data: Any


class CartaClient:
    """Bearer-authenticated, paced requests against one Carta app."""

    def __init__(self, creds: CartaCredentials) -> None:
        self.creds = creds

    def _cache_key(self) -> str:
        # Hashed: neither the cache nor the limiter registry holds the secret.
        return app_token_cache_key(
            "carta", self.creds.environment, self.creds.client_id, self.creds.client_secret, self.creds.scopes
        )

    def _limiter(self) -> RateLimiter:
        return get_shared_rate_limiter(
            f"carta:{self._cache_key()}",
            rate=_RATE_PER_SECOND,
            capacity=_BURST,
            max_concurrency=_MAX_CONCURRENCY,
        )

    async def _bearer(self, *, force_refresh: bool) -> tuple[str, str | None]:
        key = self._cache_key()
        if not force_refresh:
            cached = get_cached_app_token(key)
            if cached:
                return cached, None
        basic = base64.b64encode(f"{self.creds.client_id}:{self.creds.client_secret}".encode()).decode()
        async with egress_client(timeout=_TIMEOUT) as client:
            resp, err = await safe_request(
                client,
                "post",
                self.creds.token_url,
                PROVIDER,
                "sign in with the client ID and secret",
                headers={
                    "Accept": "application/json",
                    "User-Agent": PLATFORM_USER_AGENT,
                    "Authorization": f"Basic {basic}",
                    "Content-Type": "application/x-www-form-urlencoded",
                },
                content=urlencode({"grant_type": "CLIENT_CREDENTIALS", "scope": self.creds.scopes}),
            )
        if err or resp is None:
            # safe_request never echoes the request headers, so the secret stays out.
            return "", f"Error: {PROVIDER} sign-in failed: {(err or 'no answer').removeprefix('Error: ')}"
        try:
            body = resp.json()
        except ValueError:
            return "", f"Error: {PROVIDER} sign-in answered unreadable JSON."
        token = body.get("access_token") if isinstance(body, dict) else None
        if not isinstance(token, str) or not token:
            return "", f"Error: {PROVIDER} sign-in answered no access token."
        set_cached_app_token(key, token, _lifetime(body.get("expires_in")))
        return token, None

    async def request(
        self,
        method: str,
        path: str,
        action: str,
        *,
        params: dict[str, Any] | None = None,
        body: Any = None,
    ) -> tuple[CartaResponse | None, str | None]:
        """``(response, None)`` or ``(None, "Error: ...")``.

        A 401 mints a new bearer once (an expired token or a rotated secret);
        a 429 is retried after ``Retry-After``; a GET retries a transient 5xx.
        """
        missing = self.creds.missing()
        if missing:
            return None, (
                f"Error: the {PROVIDER} integration is missing its {', '.join(missing)}. "
                "Edit the integration and set them."
            )
        method = method.upper()
        query = {k: v for k, v in (params or {}).items() if v is not None and v != ""}
        url = f"{self.creds.api_base}{path}"
        if query:
            url = f"{url}?{urlencode({k: _query_value(v) for k, v in query.items()})}"
        body_text = None if body is None else json.dumps(body, separators=(",", ":"))
        for attempt in range(2):
            bearer, err = await self._bearer(force_refresh=attempt > 0)
            if err:
                return None, err
            send = {
                "Accept": "application/json",
                "User-Agent": PLATFORM_USER_AGENT,
                "Authorization": f"Bearer {bearer}",
            }
            extra: dict[str, Any] = {}
            if body_text is not None:
                send["Content-Type"] = "application/json"
                extra["content"] = body_text
            if attempt == 0:
                extra["expected_statuses"] = {401}
            async with self._limiter().slot(), egress_client(timeout=_TIMEOUT) as client:
                resp, err = await safe_request(
                    client,
                    method.lower(),
                    url,
                    PROVIDER,
                    action,
                    headers=send,
                    retry_statuses=TRANSIENT_RETRY_STATUSES if method == "GET" else None,
                    **extra,
                )
            if resp is not None and resp.status_code == 401 and attempt == 0:
                continue
            if err:
                return None, err
            if resp is None or not resp.content:
                return CartaResponse(None), None
            try:
                return CartaResponse(resp.json()), None
            except ValueError:
                return None, f"Error: {PROVIDER} answered unreadable JSON while trying to {action}."
        return None, f"Error: {PROVIDER} refused the credential while trying to {action}."


def _lifetime(value: Any) -> int:
    """Seconds to cache a bearer: Carta's ``expires_in`` (a string) less a margin."""
    try:
        seconds = int(str(value).strip())
    except (TypeError, ValueError):
        seconds = _TOKEN_SECONDS
    return max(30, min(seconds, _TOKEN_SECONDS * 24) - 60)


def _query_value(value: Any) -> Any:
    if isinstance(value, bool):
        return "true" if value else "false"
    return value
