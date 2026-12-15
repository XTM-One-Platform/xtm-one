# SPDX-License-Identifier: Apache-2.0

"""LearnWorlds API v2 client: credential, school host, auth, pacing, paging, dates.

LearnWorlds serves its REST API (v2) from each school's own host
(``https://<school>.learnworlds.com/admin/api/v2`` or the school's custom
domain): there is no vendor-wide API host, so the school URL is part of the
credential. It is checked like every user-supplied URL: ``https`` only, no
user info, and every connection pinned to an address the destination policy
admits (``guarded_client_options``, private ranges refused).

Auth: every request carries ``Authorization: Bearer <token>`` and
``Lw-Client: <client id>`` (without that header LearnWorlds answers 400
"Missing client_id", even on the token endpoint). The bearer is either an
access token the admin generated in the school (Settings > Developers > API)
or one minted from the client id and secret with the client credentials grant
at ``POST /admin/api/oauth2/access_token`` (a JSON body, which is why the
generic form-encoded ``oauth_token_grants`` helper does not fit). A minted
token is cached (``get_cached_app_token``) and minted again once on a 401.

Limits: 30 requests every 10 seconds per school; the shared limiter paces the
starts, ``safe_request`` retries a 429 after its ``Retry-After`` and a read
retries a transient 502/503/504. Errors come in the envelope
``{"errors": [{"code", "context", "message"}], "success": false}``, sometimes
with a 200 status: both read as failures.

The dispatcher (``integration_tools._get_token``) hands the builder the
compound ``school_url||client_id||credential_type||secret``, the secret last
and parsed greedily so a secret holding ``||`` still round-trips.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from urllib.parse import quote, urlencode, urlsplit

from app.core.egress import egress_client
from app.integrations.http import (PLATFORM_USER_AGENT,
                                   TRANSIENT_RETRY_STATUSES, RateLimiter,
                                   app_token_cache_key, drop_cached_app_token,
                                   get_cached_app_token,
                                   get_shared_rate_limiter,
                                   parse_compound_token, safe_request,
                                   set_cached_app_token)
from app.services.web_fetch import guarded_client_options

PROVIDER = "LearnWorlds"
SOURCE = "integration:learnworlds"

API_PREFIX = "/admin/api/v2"
TOKEN_PATH = "/admin/api/oauth2/access_token"  # noqa: S105 - an endpoint path, not a secret

#: How the secret column is read: a client secret (minted into a bearer) or
#: an access token generated in the school.
CREDENTIAL_TYPES = ("client_credentials", "access_token")
DEFAULT_CREDENTIAL_TYPE = "client_credentials"

_TIMEOUT = 60
#: 30 requests every 10 seconds per school: 3 starts a second, a burst of
#: 10, 5 in flight.
_RATE_PER_SECOND = 3.0
_BURST = 10.0
_MAX_CONCURRENCY = 5
# The token endpoint answers these when it refuses the client ID or secret.
_CREDENTIAL_REFUSAL_STATUSES = frozenset({400, 401, 403})
#: A list read stops after this many pages and says so (50 to 200 rows each).
MAX_PAGES = 100


@dataclass(frozen=True)
class LearnWorldsCredentials:
    """One integration's credential, as the compound token carries it."""

    school_url: str
    client_id: str
    credential_type: str
    secret: str

    @property
    def api_base(self) -> str:
        return f"{self.school_url}{API_PREFIX}"

    @property
    def token_url(self) -> str:
        return f"{self.school_url}{TOKEN_PATH}"

    def missing(self) -> list[str]:
        """The parts the credential lacks, named for the integration form."""
        secret_label = "access token" if self.credential_type == "access_token" else "client secret"
        parts = (("school URL", self.school_url), ("client ID", self.client_id), (secret_label, self.secret))
        return [label for label, value in parts if not value]


def normalize_school_url(value: str | None) -> str:
    """``https://host[:port]`` of a typed school URL, or ``""`` when it is not one.

    A bare host gets ``https://``; a path (``/admin/api/v2`` pasted from the
    API screen) is dropped; ``http``, user info or a host-less value are
    refused (empty), so a credential is never sent in clear or to a host the
    admin did not type.
    """
    raw = (value or "").strip()
    if not raw:
        return ""
    if "://" not in raw:
        raw = f"https://{raw}"
    try:
        parts = urlsplit(raw)
        port = parts.port
    except ValueError:
        return ""
    host = (parts.hostname or "").strip().lower().rstrip(".")
    if parts.scheme.lower() != "https" or not host or parts.username or parts.password:
        return ""
    if any(ch in host for ch in " /\\@"):
        return ""
    return f"https://{host}:{port}" if port else f"https://{host}"


def normalize_credential_type(value: str | None) -> str:
    key = (value or "").strip().lower()
    return key if key in CREDENTIAL_TYPES else DEFAULT_CREDENTIAL_TYPE


def build_learnworlds_token(school_url: str, client_id: str, credential_type: str, secret: str) -> str:
    """The compound token, the one shape ``_get_token`` and the tests build."""
    return "||".join(
        (
            normalize_school_url(school_url),
            (client_id or "").strip(),
            normalize_credential_type(credential_type),
            (secret or "").strip(),
        )
    )


def parse_learnworlds_token(token: str) -> LearnWorldsCredentials:
    """Split ``school_url||client_id||credential_type||secret``."""
    school_url, client_id, credential_type, secret = parse_compound_token(token or "", 4, greedy_last=True)
    return LearnWorldsCredentials(
        school_url=normalize_school_url(school_url),
        client_id=client_id.strip(),
        credential_type=normalize_credential_type(credential_type),
        secret=secret.strip(),
    )


def token_from_config(secret: str | None, extra: dict[str, Any] | None) -> str:
    """The compound token from what the integration stores.

    The client secret (or access token) is the API key column; the school
    URL, the client id and the credential type live in extra_config. Shared by
    ``_get_token`` and Test Connection.
    """
    values = extra if isinstance(extra, dict) else {}

    def _text(key: str) -> str:
        value = values.get(key)
        return value.strip() if isinstance(value, str) else ""

    return build_learnworlds_token(_text("school_url"), _text("client_id"), _text("credential_type"), secret or "")


def seg(value: Any) -> str:
    """One path segment, encoded (an email as a user id included)."""
    return quote(str(value).strip(), safe="")


# --- dates ----------------------------------------------------------------------

#: Keys LearnWorlds fills with Unix timestamps (seconds, sometimes floats).
_DATE_KEYS = frozenset(
    {
        "created",
        "modified",
        "updated",
        "published",
        "issued",
        "expires",
        "expires_on",
        "last_login",
        "signup_date",
        "enrolled",
        "enrolled_at",
        "completed",
        "completed_at",
        "start_date",
        "end_date",
        "date",
        "first_access",
        "last_access",
        "timestamp",
    }
)


def _looks_like_epoch(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if 1e12 <= number < 1e13:  # milliseconds
        number /= 1000.0
    return number if 1e8 <= number < 1e10 else None


def iso_utc(value: Any) -> str | None:
    """A LearnWorlds timestamp as ISO 8601 UTC (``2026-04-01T09:30:00Z``), or None."""
    epoch = _looks_like_epoch(value)
    if epoch is None:
        return None
    return datetime.fromtimestamp(epoch, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _is_date_key(key: str) -> bool:
    norm = key.lower()
    return norm in _DATE_KEYS or norm.endswith(("_at", "_on", "_date"))


def with_iso_dates(data: Any) -> Any:
    """*data* with every timestamp field written as ISO 8601 UTC."""
    if isinstance(data, dict):
        out: dict[str, Any] = {}
        for key, value in data.items():
            if isinstance(key, str) and _is_date_key(key) and (iso := iso_utc(value)) is not None:
                out[key] = iso
            else:
                out[key] = with_iso_dates(value)
        return out
    if isinstance(data, list):
        return [with_iso_dates(item) for item in data]
    return data


def parse_bound(value: str | None) -> float | None:
    """A ``since`` / ``until`` argument (ISO date or datetime) as epoch seconds."""
    text = (value or "").strip()
    if not text:
        return None
    try:
        moment = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError(f"'{text}' is not an ISO 8601 date (2026-01-01 or 2026-01-01T00:00:00Z)") from exc
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return moment.timestamp()


def epoch_of(value: Any) -> float | None:
    """Epoch seconds of a timestamp field, raw or already ISO."""
    epoch = _looks_like_epoch(value)
    if epoch is not None:
        return epoch
    if isinstance(value, str) and value:
        try:
            return parse_bound(value)
        except ValueError:
            return None
    return None


# --- errors ---------------------------------------------------------------------


def envelope_error(data: Any) -> str | None:
    """The message of LearnWorlds' error envelope, or None when *data* is not one."""
    if not isinstance(data, dict):
        return None
    if data.get("success") is not False and not data.get("errors") and not isinstance(data.get("error"), str):
        return None
    errors = data.get("errors")
    messages: list[str] = []
    if isinstance(errors, list):
        for err in errors:
            if isinstance(err, dict):
                text = str(err.get("message") or err.get("context") or "").strip()
                context = str(err.get("context") or "").strip()
                if text and context and context not in text:
                    text = f"{text} ({context})"
                if text:
                    messages.append(text)
            elif isinstance(err, str) and err.strip():
                messages.append(err.strip())
    elif isinstance(data.get("error"), str):
        messages.append(data["error"].strip())
    return "; ".join(messages)[:300] or "the request was refused"


def is_not_found(err: str) -> bool:
    """Whether a request error is LearnWorlds' 404 (an empty listing, an unknown id)."""
    text = err.lower()
    return "404" in text or "not found" in text


def is_forbidden(err: str) -> bool:
    """Whether a request error is a 403 (the plan has no API access, or a scope is missing)."""
    text = err.lower()
    return "403" in text or "access denied" in text or "forbidden" in text


@dataclass
class LearnWorldsPage:
    """The rows of a listing read to its end (or to the page cap)."""

    rows: list[Any]
    total: int | None
    pages_read: int
    truncated: bool


class LearnWorldsClient:
    """Bearer-authenticated, paced requests against one school."""

    def __init__(self, creds: LearnWorldsCredentials) -> None:
        self.creds = creds

    def _limiter(self) -> RateLimiter:
        # One bucket per school and client (the limit is per school); hashed
        # so the registry never holds a secret.
        key = app_token_cache_key("learnworlds", self.creds.school_url, self.creds.client_id)
        return get_shared_rate_limiter(
            f"learnworlds:{key}", rate=_RATE_PER_SECOND, capacity=_BURST, max_concurrency=_MAX_CONCURRENCY
        )

    def _token_cache_key(self) -> str:
        return app_token_cache_key("learnworlds-token", self.creds.token_url, self.creds.client_id, self.creds.secret)

    def _client(self) -> Any:
        # Every connection pinned to an address the destination policy admits.
        return egress_client(timeout=_TIMEOUT, follow_redirects=False, **guarded_client_options(allow_private=False))

    async def _mint(self) -> tuple[str, str | None]:
        """Mint a bearer with the client credentials grant."""
        headers = {
            "Accept": "application/json",
            "Content-Type": "application/json",
            "User-Agent": PLATFORM_USER_AGENT,
            "Lw-Client": self.creds.client_id,
        }
        body = json.dumps(
            {"client_id": self.creds.client_id, "client_secret": self.creds.secret, "grant_type": "client_credentials"}
        )
        async with self._limiter().slot(), self._client() as client:
            resp, err = await safe_request(
                client,
                "post",
                self.creds.token_url,
                PROVIDER,
                "mint an access token (client credentials)",
                headers=headers,
                content=body,
                expected_statuses=set(),
            )
        payload: Any = None
        if resp is not None:
            try:
                payload = resp.json()
            except ValueError:
                payload = None
        if resp is None:
            # No HTTP answer at all: nothing refused the credential, the host is the suspect.
            return "", (
                f"Error: {PROVIDER} did not answer on {self.creds.school_url}: "
                "check the school URL and that the school is reachable."
            )
        if err:
            if resp.status_code in _CREDENTIAL_REFUSAL_STATUSES:
                detail = envelope_error(payload) if payload is not None else None
                reason = f": {detail}" if detail else ""
                return "", (
                    f"Error: {PROVIDER} refused the client ID or client secret (HTTP {resp.status_code}{reason}). "
                    "Check them in Settings > Developers > API of the school."
                )
            return "", err
        refused = envelope_error(payload)
        token_data = payload.get("tokenData") if isinstance(payload, dict) else None
        token = token_data.get("access_token") if isinstance(token_data, dict) else None
        if refused or not isinstance(token, str) or not token.strip():
            return "", f"Error: {PROVIDER} answered no access token ({refused or 'empty answer'})."
        expires_in = token_data.get("expires_in") if isinstance(token_data, dict) else None
        set_cached_app_token(
            self._token_cache_key(), token.strip(), expires_in if isinstance(expires_in, int) else None
        )
        return token.strip(), None

    async def _bearer(self, *, force_refresh: bool) -> tuple[str, str | None]:
        if self.creds.credential_type == "access_token":
            return self.creds.secret, None
        if force_refresh:
            drop_cached_app_token(self._token_cache_key())
        else:
            cached = get_cached_app_token(self._token_cache_key())
            if cached:
                return cached, None
        return await self._mint()

    async def request(
        self,
        method: str,
        path: str,
        action: str,
        *,
        params: dict[str, Any] | None = None,
        body: Any = None,
    ) -> tuple[Any, str | None]:
        """``(parsed body, None)`` or ``(None, "Error: ...")``.

        A 401 mints a new token once (client credentials); an access token
        refused is named as such. A 429 is retried after ``Retry-After``; a
        GET retries a transient 5xx; a write is never retried.
        """
        missing = self.creds.missing()
        if missing:
            return None, (
                f"Error: the {PROVIDER} integration is missing its {', '.join(missing)}"
                + (" (the school URL must be an https address)" if "school URL" in missing else "")
                + ". Edit the integration and set them."
            )
        method = method.upper()
        query = {key: value for key, value in (params or {}).items() if value is not None and value != ""}
        url = f"{self.creds.api_base}{path}"
        if query:
            url = f"{url}?{urlencode(query, doseq=True)}"
        body_text = None if body is None else json.dumps(body, separators=(",", ":"))
        attempts = 2 if self.creds.credential_type == "client_credentials" else 1
        for attempt in range(attempts):
            bearer, err = await self._bearer(force_refresh=attempt > 0)
            if err:
                return None, err
            headers = {
                "Accept": "application/json",
                "User-Agent": PLATFORM_USER_AGENT,
                "Authorization": f"Bearer {bearer}",
                "Lw-Client": self.creds.client_id,
            }
            extra: dict[str, Any] = {}
            if body_text is not None:
                headers["Content-Type"] = "application/json"
                extra["content"] = body_text
            if attempt + 1 < attempts:
                extra["expected_statuses"] = {401}
            async with self._limiter().slot(), self._client() as client:
                resp, err = await safe_request(
                    client,
                    method.lower(),
                    url,
                    PROVIDER,
                    action,
                    headers=headers,
                    retry_statuses=TRANSIENT_RETRY_STATUSES if method == "GET" else None,
                    **extra,
                )
            if resp is not None and resp.status_code == 401 and attempt + 1 < attempts:
                continue
            if err:
                if "401" in err and self.creds.credential_type == "access_token":
                    return None, (
                        f"Error: {PROVIDER} refused the access token while trying to {action}: it expired or "
                        "was revoked. Generate a new one in Settings > Developers > API and edit the integration."
                    )
                return None, err
            if resp is None or not resp.content:
                return None, None
            try:
                data = resp.json()
            except ValueError:
                return None, f"Error: {PROVIDER} answered unreadable JSON while trying to {action}."
            refused = envelope_error(data)
            if refused:
                return None, f"Error: {PROVIDER} refused to {action}: {refused}"
            return data, None
        return None, f"Error: {PROVIDER} refused the credential while trying to {action}."

    async def all_pages(
        self,
        path: str,
        action: str,
        *,
        params: dict[str, Any] | None = None,
        max_pages: int = MAX_PAGES,
    ) -> tuple[LearnWorldsPage | None, str | None]:
        """Every row of a paginated listing, page after page to its last one.

        LearnWorlds answers ``{"data": [...], "meta": {"page", "totalItems",
        "totalPages"}}``; an empty listing is sometimes a 404 ("No ... found"),
        read as no rows.
        """
        rows: list[Any] = []
        total: int | None = None
        page = 1
        pages_read = 0
        while page <= max_pages:
            data, err = await self.request(
                "GET", path, f"{action} (page {page})", params={**(params or {}), "page": page}
            )
            if err:
                if pages_read == 0 and is_not_found(err):
                    return LearnWorldsPage([], 0, 0, False), None
                if pages_read == 0:
                    return None, err
                return LearnWorldsPage(rows, total, pages_read, True), None
            pages_read += 1
            items = data.get("data") if isinstance(data, dict) else data
            batch = items if isinstance(items, list) else []
            rows.extend(batch)
            meta = data.get("meta") if isinstance(data, dict) else None
            meta = meta if isinstance(meta, dict) else {}
            if isinstance(meta.get("totalItems"), int):
                total = meta["totalItems"]
            total_pages = meta.get("totalPages")
            if isinstance(total_pages, int):
                done = page >= total_pages
            else:
                done = not meta or (total is not None and len(rows) >= total)
            if not batch or done:
                break
            page += 1
        truncated = page > max_pages
        return LearnWorldsPage(rows, total, pages_read, truncated), None
