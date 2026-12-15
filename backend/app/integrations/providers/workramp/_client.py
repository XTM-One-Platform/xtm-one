# SPDX-License-Identifier: Apache-2.0

"""WorkRamp (Learn:Up by Confirm) REST client: credential, region, pacing, paging.

WorkRamp serves one REST API per region: ``https://app.workramp.com`` and,
for EU customers, ``https://app.eu.workramp.com`` (``getting-started``). Every
call carries ``Authorization: Bearer <API token>`` (``headers``); the token is
issued in the WorkRamp admin console for the enterprise. The Customer
Academy endpoints also take an ``academy_id`` path parameter, the id shown in
the admin console URL once the academy is open (``academy-id``).

Rate limits (``getting-started``): 3,000 calls an hour sustained, bursts to
13,000. One shared bucket per credential paces every call under that; a 429
is retried after ``Retry-After`` by ``safe_request``; reads retry a transient
5xx, writes are never retried.

Lists answer ``{page, per_page, has_more, data: {<rows key>: [...]}}`` (the
v1 JSON shape) or a bare array (the oldest endpoints): ``list_all`` reads
every page of the first and the single page of the second.

The dispatcher (``integration_tools._get_token``) hands the builder the
compound ``base_url||academy_id||api_token``, the token last and parsed
greedily so a token holding ``||`` still round-trips.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote, urlencode

from app.core.egress import egress_client
from app.integrations.http import (PLATFORM_USER_AGENT,
                                   TRANSIENT_RETRY_STATUSES, RateLimiter,
                                   app_token_cache_key,
                                   get_shared_rate_limiter,
                                   parse_compound_token, safe_request)

PROVIDER = "WorkRamp"
SOURCE = "integration:workramp"

#: The API host of each region an admin picks.
REGION_HOSTS: dict[str, str] = {
    "us": "https://app.workramp.com",
    "eu": "https://app.eu.workramp.com",
}
DEFAULT_REGION = "us"

_TIMEOUT = 60
#: 3,000 calls an hour sustained (under one a second): a bucket of 0.8 a
#: second with a burst of 20 and 4 in flight stays under it; WorkRamp allows
#: bursts to 13,000 an hour, so a short paging run is not throttled.
_RATE_PER_SECOND = 0.8
_BURST = 20.0
_MAX_CONCURRENCY = 4
#: The most rows ``list_all`` collects before it stops and says so.
MAX_ROWS = 5000
#: The page size ``list_all`` asks for (WorkRamp caps per_page at 100).
PAGE_SIZE = 100


def resolve_base_url(region: str | None) -> str:
    """The API host of *region* (``us`` / ``eu``), the US host by default."""
    return REGION_HOSTS.get((region or "").strip().lower(), REGION_HOSTS[DEFAULT_REGION])


@dataclass(frozen=True)
class WorkRampCredentials:
    """One integration's credential, as the compound token carries it."""

    base_url: str
    academy_id: str
    api_token: str

    def missing(self) -> list[str]:
        """The parts the credential lacks, named for the integration form."""
        return [] if self.api_token else ["API token"]


def build_workramp_token(base_url: str, academy_id: str, api_token: str) -> str:
    """The compound token, the one shape ``_get_token`` and the tests build."""
    return "||".join(((base_url or "").strip(), (academy_id or "").strip(), (api_token or "").strip()))


def parse_workramp_token(token: str) -> WorkRampCredentials:
    """Split ``base_url||academy_id||api_token``; a bare token is a US token with no academy."""
    raw = token or ""
    if "||" not in raw:
        return WorkRampCredentials(REGION_HOSTS[DEFAULT_REGION], "", raw.strip())
    base_url, academy_id, api_token = parse_compound_token(raw, 3, greedy_last=True)
    base = base_url.strip().rstrip("/") or REGION_HOSTS[DEFAULT_REGION]
    if base not in REGION_HOSTS.values():
        # Only the two documented hosts: the compound never points the token elsewhere.
        base = REGION_HOSTS[DEFAULT_REGION]
    return WorkRampCredentials(base, academy_id.strip(), api_token.strip())


def token_from_config(secret: str | None, extra: dict[str, Any] | None) -> str:
    """The compound token from what the integration stores.

    The API token is the API key column; the region and the academy id live
    in extra_config. Shared by ``_get_token`` and Test Connection.
    """
    values = extra if isinstance(extra, dict) else {}
    region = values.get("region")
    academy = values.get("academy_id")
    return build_workramp_token(
        resolve_base_url(region if isinstance(region, str) else ""),
        academy.strip() if isinstance(academy, str) else "",
        secret or "",
    )


def seg(value: Any) -> str:
    """One path segment, encoded."""
    return quote(str(value).strip(), safe="")


@dataclass
class WorkRampResponse:
    """A successful answer: its parsed body, or its raw bytes."""

    data: Any
    content: bytes
    content_type: str


def rows_of(data: Any) -> tuple[list[Any] | None, bool]:
    """``(rows, has_more)`` of one list answer, ``(None, False)`` when it holds no list.

    A bare array is one page. A v1 envelope holds its rows under ``data`` as
    the one list it carries (``data.guides``, ``data.assignments``...).
    """
    if isinstance(data, list):
        return data, False
    if not isinstance(data, dict):
        return None, False
    has_more = bool(data.get("has_more"))
    inner = data.get("data")
    if isinstance(inner, list):
        return inner, has_more
    if isinstance(inner, dict):
        lists = [value for value in inner.values() if isinstance(value, list)]
        if len(lists) == 1:
            return lists[0], has_more
        # Several lists (a user's assignments by type): the caller reads them whole.
        return None, has_more
    for key, value in data.items():
        if isinstance(value, list) and key not in ("errors",):
            return value, has_more
    return None, has_more


class WorkRampClient:
    """Bearer-authenticated, paced requests against one WorkRamp enterprise."""

    def __init__(self, creds: WorkRampCredentials) -> None:
        self.creds = creds

    def _limiter(self) -> RateLimiter:
        # Hashed: the limiter registry never holds the token.
        key = app_token_cache_key("workramp", self.creds.base_url, self.creds.api_token)
        return get_shared_rate_limiter(
            f"workramp:{key}", rate=_RATE_PER_SECOND, capacity=_BURST, max_concurrency=_MAX_CONCURRENCY
        )

    async def request(
        self,
        method: str,
        path: str,
        action: str,
        *,
        params: dict[str, Any] | None = None,
        body: Any = None,
        form: dict[str, Any] | None = None,
    ) -> tuple[WorkRampResponse | None, str | None]:
        """``(response, None)`` or ``(None, "Error: ...")``. The token is never echoed."""
        missing = self.creds.missing()
        if missing:
            return None, (
                f"Error: the {PROVIDER} integration is missing its {', '.join(missing)}. "
                "Edit the integration and set it."
            )
        method = method.upper()
        query = {key: value for key, value in (params or {}).items() if value is not None and value != ""}
        url = f"{self.creds.base_url}{path}"
        if query:
            url = f"{url}?{urlencode(_query_values(query), doseq=True)}"
        headers = {
            "Accept": "application/json",
            "User-Agent": PLATFORM_USER_AGENT,
            "Authorization": f"Bearer {self.creds.api_token}",
        }
        extra: dict[str, Any] = {}
        if form is not None:
            headers["Content-Type"] = "application/x-www-form-urlencoded"
            extra["content"] = urlencode(_query_values(form), doseq=True)
        elif body is not None:
            headers["Content-Type"] = "application/json"
            extra["content"] = json.dumps(body, separators=(",", ":"))
        async with self._limiter().slot(), egress_client(timeout=_TIMEOUT) as client:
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
        if err:
            return None, err
        if resp is None or not resp.content:
            return WorkRampResponse(None, b"", ""), None
        content_type = (resp.headers.get("content-type") or "").split(";")[0].strip().lower()
        try:
            return WorkRampResponse(resp.json(), resp.content, content_type), None
        except ValueError:
            if content_type == "application/json" or content_type.endswith("+json"):
                return None, f"Error: {PROVIDER} answered unreadable JSON while trying to {action}."
            return WorkRampResponse(None, resp.content, content_type), None

    async def list_all(
        self, path: str, action: str, params: dict[str, Any] | None = None, *, max_rows: int = MAX_ROWS
    ) -> tuple[list[Any] | None, bool, str | None, Any]:
        """Every row of a paged list: ``(rows, truncated, error, first_answer)``.

        Pages with ``page`` / ``per_page`` while ``has_more`` is true; a bare
        array is one page. An error after the first page keeps the rows read.
        ``rows`` is ``None`` when the first answer holds no single list (an
        object such as an event with its sessions): the caller renders
        ``first_answer`` whole.
        """
        rows: list[Any] = []
        first: Any = None
        page = int((params or {}).get("page") or 1)
        while True:
            query = {**(params or {}), "page": page, "per_page": PAGE_SIZE}
            resp, err = await self.request("GET", path, action, params=query)
            if err or resp is None:
                return rows, False, err or f"Error: {PROVIDER} answered nothing while trying to {action}.", first
            if first is None:
                first = resp.data
            batch, has_more = rows_of(resp.data)
            if batch is None:
                return (rows if rows else None), False, None, first
            rows.extend(batch)
            if len(rows) >= max_rows:
                return rows[:max_rows], len(rows) > max_rows or has_more, None, first
            if not has_more or not batch:
                return rows, False, None, first
            page += 1


def _query_values(query: dict[str, Any]) -> dict[str, Any]:
    """Booleans as ``true``/``false``; lists repeated (``userEmails[]=a&userEmails[]=b``)."""
    out: dict[str, Any] = {}
    for key, value in query.items():
        if isinstance(value, bool):
            out[key] = "true" if value else "false"
        elif isinstance(value, (list, tuple)):
            out[key] = [str(v) for v in value]
        else:
            out[key] = value
    return out
