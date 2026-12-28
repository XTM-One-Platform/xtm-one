# SPDX-License-Identifier: Apache-2.0

"""Abliteration integration - the organization, spend, projects and API keys of an Abliteration account.

Abliteration (https://abliteration.ai) serves its models behind OpenAI- and
Anthropic-compatible APIs, with customer-controlled policies. This module is
its **Administration API** (``/v1/organization/*``), which the integration's
console (``api/v1/abliteration.py``), its read tools and the dashboard it
ships (``app/data/integration_dashboards/abliteration.json``) use: the prepaid
balance, the spend limits, the costs and completion usage over time, the
projects and their API keys, the policies.

Two credentials, both stored on the integration:

* the **Admin API key** (``api_key_enc``) - the organization's management
  credential, scoped by permissions (``billing:read``, ``projects:read``...).
  Abliteration refuses it for inference;
* the **Project API key** (``extra_config.project_api_key``, optional) - an
  ``ak_...`` inference key. It reads the models its project may use and the
  organization's credits. Abliteration refuses it on the Administration API.

Every call goes to the one fixed host through an ``egress_client``: when the
integration is routed through a relay group, the caller sets its route
(``egress_route``) and the request leaves from the relay. A value a caller
chose (a project, key or policy id) is validated before it reaches a URL, and
a body is read in bounded raw chunks. An upstream failure is raised as
:class:`AbliterationError`, whose ``public_message`` is a fixed sentence:
Abliteration's own wording only reaches the log.

API reference: https://docs.abliteration.ai/administration/overview
OpenAPI spec: https://api.abliteration.ai/openapi.json
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any

import httpx

from app.core.egress import egress_client
from app.integrations.http import PLATFORM_USER_AGENT
from app.tools.base import CallableToolExecutor, ToolDefinition
from app.tools.effects import Effects

logger = logging.getLogger(__name__)

PROVIDER = "abliteration"
BASE_URL = "https://api.abliteration.ai"
#: The extra-config key the Project API key is stored under. Its name makes the
#: integration API redact it (``_is_sensitive_setting_name``).
PROJECT_KEY_FIELD = "project_api_key"

_SOURCE = "integration:abliteration"
_TIMEOUT = httpx.Timeout(20.0, connect=10.0)
#: The largest answer read: a year of daily usage grouped by model is well under it.
_MAX_BODY_BYTES = 8 * 1024 * 1024
#: Lists page by at most 100 (``limit``); an organization with more than this is
#: listed up to it, and the answer says so (``truncated``).
_PAGE_SIZE = 100
_MAX_PAGES = 10
#: The longest window the console and the tools read, in days.
MAX_DAYS = 90
#: The projects whose own spend limit a listing reads, at most, and how many at once.
_MAX_PROJECT_LIMITS = 50
_LIMIT_CONCURRENCY = 5

#: A project, API key or policy id: the API takes up to 200 characters; these
#: are the characters its ids are made of. Anything else never reaches a URL.
RESOURCE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,200}$")

PROJECT_STATUSES = ("active", "archived", "suspended")
KEY_STATUSES = ("active", "revoked", "expired", "suspended")
STANDING_STATUSES = ("good", "payment_required", "past_due", "blocked")
POLICY_STATES = ("draft", "monitoring", "enforcing", "paused")
#: How the costs are split within a day; ``total`` is not split.
COST_GROUPS = ("total", "project", "line_item")
_COST_GROUP_FIELD = {"project": "project_id", "line_item": "line_item"}


class AbliterationError(Exception):
    """A call Abliteration refused or could not answer.

    ``kind`` decides the HTTP status the console answers with; ``public_message``
    is what the caller is shown. ``detail`` is for the log only: it may carry
    Abliteration's own wording, which is never sent back.
    """

    def __init__(self, kind: str, public_message: str, *, detail: str = "") -> None:
        super().__init__(public_message)
        self.kind = kind
        self.public_message = public_message
        self.detail = detail


#: Said when a route needs the Project API key and the integration has none, or it was refused.
PROJECT_KEY_REQUIRED_MESSAGE = "This needs an Abliteration Project API key (ak_...). Add one in the Configuration tab."

_PUBLIC_MESSAGES = {
    "auth": "Abliteration refused the integration's credentials. Replace them in the Configuration tab.",
    "project_key_required": PROJECT_KEY_REQUIRED_MESSAGE,
    "not_found": "Abliteration has no such resource in this organization.",
    "conflict": "Abliteration refused the change because of a conflict. Reload and try again.",
    "rate_limited": "Abliteration is rate limiting these requests. Try again in a minute.",
    "invalid_request": "Abliteration refused the request.",
    "unavailable": "Abliteration could not be reached. Try again later.",
    "invalid_response": "Abliteration sent an answer this page cannot read.",
}


def _error(kind: str, detail: str = "") -> AbliterationError:
    return AbliterationError(kind, _PUBLIC_MESSAGES[kind], detail=detail)


def _forbidden(permission: str | None, detail: str) -> AbliterationError:
    """A 403: the key lacks a permission. Named from this module's own constant, never from the answer."""
    message = (
        f"The Admin API key lacks the '{permission}' permission. Create one that has it in the "
        "Abliteration Console (Admin API keys) and replace it in the Configuration tab."
        if permission
        else "The Admin API key is not allowed to do this."
    )
    return AbliterationError("forbidden", message, detail=detail)


def is_valid_resource_id(value: str) -> bool:
    return bool(RESOURCE_ID_RE.fullmatch(value or ""))


def _checked_id(value: str, what: str) -> str:
    if not is_valid_resource_id(value):
        raise _error("invalid_request", f"invalid {what} id")
    return value


# ---------------------------------------------------------------------------
# Transport
# ---------------------------------------------------------------------------


def _upstream_message(body: bytes) -> str:
    """Abliteration's error code and sentence, for the log only, quoted and truncated."""
    try:
        parsed = json.loads(body.decode("utf-8", errors="replace"))
        error = parsed.get("error") if isinstance(parsed, dict) else None
        if isinstance(error, dict):
            text = f"{error.get('code')}: {error.get('message')}"
        else:
            text = body[:200].decode("utf-8", errors="replace")
    except (ValueError, AttributeError):
        text = body[:200].decode("utf-8", errors="replace")
    return repr(text[:200])


async def _read_capped(response: httpx.Response) -> bytes:
    """The raw body, at most ``_MAX_BODY_BYTES``; one byte more ends the transfer."""
    encoding = (response.headers.get("content-encoding") or "identity").strip().lower()
    if encoding not in ("", "identity"):
        raise _error("invalid_response", f"content-encoding {encoding[:40]!r}")
    chunks: list[bytes] = []
    total = 0
    async for chunk in response.aiter_raw():
        total += len(chunk)
        if total > _MAX_BODY_BYTES:
            raise _error("invalid_response", "body over the size cap")
        chunks.append(chunk)
    return b"".join(chunks)


async def request(
    method: str,
    path: str,
    *,
    key: str,
    action: str,
    permission: str | None = None,
    params: dict[str, Any] | None = None,
    json_body: dict[str, Any] | None = None,
    idempotent_create: bool = False,
    project_key: bool = False,
    client: httpx.AsyncClient | None = None,
) -> Any:
    """Call ``BASE_URL + path`` and return the parsed JSON body (``None`` for an empty one).

    ``path`` is always built by this module from validated parts. ``permission``
    names the Admin API key permission the route needs, so that a 403 tells
    which one is missing; ``project_key`` says the route takes the Project API
    key, so that a 401 is reported as that key's. ``idempotent_create`` sends the
    ``Idempotency-Key`` the API requires on creates: a new one per call, since
    this module never retries a create.
    """
    if not path.startswith("/v1/") or "//" in path or ".." in path:
        raise ValueError(f"unexpected Abliteration path {path!r}")
    headers = {
        "Accept": "application/json",
        "Accept-Encoding": "identity",
        "User-Agent": PLATFORM_USER_AGENT,
        "Authorization": f"Bearer {key.strip()}",
    }
    if idempotent_create:
        headers["Idempotency-Key"] = f"xtm-one-{uuid.uuid4().hex}"

    async def _send(c: httpx.AsyncClient) -> Any:
        try:
            async with c.stream(
                method, f"{BASE_URL}{path}", headers=headers, params=params, json=json_body
            ) as response:
                body = await _read_capped(response)
                status = response.status_code
                content_type = (response.headers.get("content-type") or "").lower()
        except AbliterationError:
            raise
        except httpx.HTTPError as exc:
            raise _error("unavailable", f"{action}: {type(exc).__name__}") from exc

        if status >= 400:
            upstream = _upstream_message(body)
            logger.warning("Abliteration %s answered %s: %s", action, status, upstream)
            if status == 401:
                raise _error("project_key_required" if project_key else "auth", f"{action}: 401 {upstream}")
            if status == 403:
                raise _forbidden(permission, f"{action}: 403 {upstream}")
            if status == 404:
                raise _error("not_found", f"{action}: 404 {upstream}")
            if status == 409:
                raise _error("conflict", f"{action}: 409 {upstream}")
            if status == 429:
                raise _error("rate_limited", f"{action}: 429")
            if status in (400, 413, 422):
                raise _error("invalid_request", f"{action}: {status} {upstream}")
            raise _error("unavailable", f"{action}: {status} {upstream}")
        if not body.strip():
            return None
        if "json" not in content_type:
            raise _error("invalid_response", f"{action}: content-type {content_type[:60]!r}")
        try:
            return json.loads(body)
        except ValueError as exc:
            raise _error("invalid_response", f"{action}: not JSON") from exc

    if client is not None:
        return await _send(client)
    async with egress_client(timeout=_TIMEOUT, follow_redirects=False) as owned:
        return await _send(owned)


# ---------------------------------------------------------------------------
# Value hygiene - every field below is Abliteration's, so it is typed on the way in
# ---------------------------------------------------------------------------


def _str(value: Any, limit: int = 200) -> str | None:
    return value[:limit] if isinstance(value, str) else None


def _int(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _count(value: Any) -> int:
    number = _int(value)
    return number if number is not None and number >= 0 else 0


def _usd(value: Any) -> float | None:
    """A USD amount the API writes as a decimal string (``"12.345678"``), or a number."""
    if isinstance(value, bool) or value is None:
        return None
    try:
        amount = Decimal(str(value)) if isinstance(value, (str, int, float)) else None
    except InvalidOperation:
        return None
    if amount is None or not amount.is_finite():
        return None
    return float(amount)


def _one_of(value: Any, allowed: tuple[str, ...]) -> str | None:
    return value if isinstance(value, str) and value in allowed else None


def _timestamp(value: Any) -> str | None:
    """Unix seconds as an ISO 8601 UTC instant."""
    seconds = _int(value)
    if seconds is None or seconds < 0:
        return None
    try:
        return datetime.fromtimestamp(seconds, UTC).isoformat()
    except (OverflowError, OSError, ValueError):
        return None


def _str_list(value: Any, limit: int = 40) -> list[str]:
    if not isinstance(value, list):
        return []
    return [item[:80] for item in value[:limit] if isinstance(item, str)]


def _records(payload: Any, action: str) -> list[dict]:
    if not isinstance(payload, dict) or not isinstance(payload.get("data"), list):
        raise _error("invalid_response", f"{action}: no data list")
    return [item for item in payload["data"] if isinstance(item, dict)]


def _price_per_million(value: Any) -> float | None:
    """A per-token USD price string as USD per million tokens."""
    price = _usd(value)
    return None if price is None or price < 0 else round(price * 1_000_000, 6)


# ---------------------------------------------------------------------------
# Organization and billing
# ---------------------------------------------------------------------------


def normalize_organization(data: Any) -> dict[str, Any]:
    if not isinstance(data, dict):
        raise _error("invalid_response", "organization: not an object")
    return {
        "id": _str(data.get("id")),
        "name": _str(data.get("name"), 200),
        "created_at": _timestamp(data.get("created_at")),
    }


async def get_organization(admin_key: str) -> dict[str, Any]:
    return normalize_organization(
        await request("GET", "/v1/organization", key=admin_key, action="organization", permission="organization:read")
    )


def normalize_balance(data: Any) -> dict[str, Any]:
    if not isinstance(data, dict):
        raise _error("invalid_response", "balance: not an object")
    return {
        "available_usd": _usd(data.get("available_usd")) or 0.0,
        "reserved_usd": _usd(data.get("reserved_usd")) or 0.0,
        "owed_usd": _usd(data.get("owed_usd")) or 0.0,
        "standing_status": _one_of(data.get("standing_status"), STANDING_STATUSES),
    }


async def get_balance(admin_key: str) -> dict[str, Any]:
    return normalize_balance(
        await request("GET", "/v1/organization/balance", key=admin_key, action="balance", permission="billing:read")
    )


def normalize_spend_limit(data: Any) -> dict[str, Any]:
    if not isinstance(data, dict):
        raise _error("invalid_response", "spend limit: not an object")
    basis_points = _int(data.get("alert_threshold_basis_points"))
    return {
        "scope": _one_of(data.get("scope"), ("organization", "project")),
        "project_id": _str(data.get("project_id")),
        "amount_usd": _usd(data.get("amount_usd")),
        "period": _str(data.get("period"), 20) or "monthly",
        "status": _str(data.get("status"), 20),
        "alert_threshold_percent": basis_points / 100
        if basis_points is not None and 0 <= basis_points <= 10_000
        else None,
        "updated_at": _timestamp(data.get("updated_at")),
    }


def _spend_limit_path(project_id: str | None) -> str:
    if project_id is None:
        return "/v1/organization/spend_limit"
    return f"/v1/organization/projects/{_checked_id(project_id, 'project')}/spend_limit"


async def get_spend_limit(admin_key: str, project_id: str | None = None) -> dict[str, Any] | None:
    """The monthly spend limit of the organization, or of one project; ``None`` when none is set."""
    try:
        data = await request(
            "GET", _spend_limit_path(project_id), key=admin_key, action="spend limit", permission="spend_limits:read"
        )
    except AbliterationError as exc:
        if exc.kind == "not_found":
            return None
        raise
    return normalize_spend_limit(data)


def _amount_text(amount_usd: Decimal) -> str:
    """The amount as the API's decimal string: at most 12 integer digits and 6 decimals."""
    quantized = amount_usd.quantize(Decimal("0.000001"))
    if quantized < 0 or quantized >= Decimal(10) ** 12:
        raise _error("invalid_request", "spend limit amount out of range")
    return format(quantized.normalize(), "f")


async def set_spend_limit(
    admin_key: str, amount_usd: Decimal, *, alert_threshold_percent: float | None = None, project_id: str | None = None
) -> dict[str, Any]:
    body: dict[str, Any] = {"amount_usd": _amount_text(amount_usd)}
    if alert_threshold_percent is not None:
        body["alert_threshold_basis_points"] = round(alert_threshold_percent * 100)
    data = await request(
        "POST", _spend_limit_path(project_id), key=admin_key, action="set spend limit",
        permission="spend_limits:write", json_body=body,
    )  # fmt: skip
    return normalize_spend_limit(data)


async def delete_spend_limit(admin_key: str, project_id: str | None = None) -> None:
    await request(
        "DELETE",
        _spend_limit_path(project_id),
        key=admin_key,
        action="delete spend limit",
        permission="spend_limits:write",
    )


# ---------------------------------------------------------------------------
# Costs and usage
# ---------------------------------------------------------------------------


def window(days: int, *, now: datetime | None = None) -> tuple[int, list[str]]:
    """The start (Unix seconds, a UTC midnight) of the last *days* days, today included, and those days."""
    days = max(1, min(int(days), MAX_DAYS))
    today = (now or datetime.now(UTC)).astimezone(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
    first = today - timedelta(days=days - 1)
    return int(first.timestamp()), [(first + timedelta(days=i)).date().isoformat() for i in range(days)]


def month_start(now: datetime | None = None) -> int:
    current = (now or datetime.now(UTC)).astimezone(UTC)
    return int(current.replace(day=1, hour=0, minute=0, second=0, microsecond=0).timestamp())


def _day(seconds: Any) -> str | None:
    value = _int(seconds)
    if value is None or value < 0:
        return None
    try:
        return datetime.fromtimestamp(value, UTC).date().isoformat()
    except (OverflowError, OSError, ValueError):
        return None


async def _buckets(
    admin_key: str, path: str, action: str, params: dict[str, Any], *, page_limit: int
) -> tuple[list[dict], bool]:
    """Every bucket of a paged costs or usage answer (``page`` / ``next_page``), and whether it was cut."""
    buckets: list[dict] = []
    page: str | None = None
    for _ in range(_MAX_PAGES):
        query = {**params, "limit": page_limit, **({"page": page} if page else {})}
        payload = await request("GET", path, key=admin_key, action=action, permission="billing:read", params=query)
        buckets.extend(_records(payload, action))
        page = _str(payload.get("next_page"), 500) if payload.get("has_more") is True else None
        if not page:
            return buckets, False
    return buckets, True


def normalize_cost_buckets(buckets: list[dict]) -> list[dict]:
    """``GET /costs`` buckets as ``{day, results: [{amount_usd, line_item, project_id, api_key_id}]}``."""
    rows = []
    for bucket in buckets:
        day = _day(bucket.get("start_time"))
        if day is None:
            continue
        results = []
        for result in bucket.get("results") or []:
            if not isinstance(result, dict):
                continue
            amount = result.get("amount") if isinstance(result.get("amount"), dict) else {}
            results.append({
                "amount_usd": _usd(amount.get("value")) or 0.0,
                "line_item": _str(result.get("line_item"), 120),
                "project_id": _str(result.get("project_id")),
                "api_key_id": _str(result.get("api_key_id")),
            })  # fmt: skip
        rows.append({"day": day, "results": results})
    return rows


async def get_costs(admin_key: str, *, start_time: int, group_by: str = "total") -> tuple[list[dict], bool]:
    """Daily costs since *start_time*, split by *group_by* (:data:`COST_GROUPS`); and whether the answer was cut."""
    if group_by not in COST_GROUPS:
        raise _error("invalid_request", f"cost group {group_by!r}")
    params: dict[str, Any] = {"start_time": start_time}
    if group_by in _COST_GROUP_FIELD:
        params["group_by"] = [_COST_GROUP_FIELD[group_by]]
    buckets, truncated = await _buckets(admin_key, "/v1/organization/costs", "costs", params, page_limit=180)
    return normalize_cost_buckets(buckets), truncated


_USAGE_FIELDS = ("input_tokens", "input_cached_tokens", "output_tokens", "num_model_requests")


def normalize_usage_buckets(buckets: list[dict]) -> list[dict]:
    """``GET /usage/completions`` buckets as ``{day, results: [{model, project_id, input_tokens, ...}]}``."""
    rows = []
    for bucket in buckets:
        day = _day(bucket.get("start_time"))
        if day is None:
            continue
        results = []
        for result in bucket.get("results") or []:
            if not isinstance(result, dict):
                continue
            results.append({
                "model": _str(result.get("model"), 120),
                "project_id": _str(result.get("project_id")),
                **{field: _count(result.get(field)) for field in _USAGE_FIELDS},
            })  # fmt: skip
        rows.append({"day": day, "results": results})
    return rows


async def get_usage(admin_key: str, *, start_time: int, by_model: bool = False) -> tuple[list[dict], bool]:
    """Daily completion usage since *start_time*, per model when *by_model*; and whether the answer was cut."""
    params: dict[str, Any] = {"start_time": start_time, "bucket_width": "1d"}
    if by_model:
        params["group_by"] = ["model"]
    buckets, truncated = await _buckets(
        admin_key, "/v1/organization/usage/completions", "usage", params, page_limit=MAX_DAYS
    )
    return normalize_usage_buckets(buckets), truncated


# ---------------------------------------------------------------------------
# Projects and their API keys
# ---------------------------------------------------------------------------


async def _list_all(admin_key: str, path: str, action: str, permission: str, params: dict[str, Any] | None = None):
    """Every item of a cursor list (``after`` = the last id), up to ``_MAX_PAGES`` pages; and whether it was cut."""
    items: list[dict] = []
    after: str | None = None
    for _ in range(_MAX_PAGES):
        query = {**(params or {}), "limit": _PAGE_SIZE, **({"after": after} if after else {})}
        payload = await request("GET", path, key=admin_key, action=action, permission=permission, params=query)
        page = _records(payload, action)
        items.extend(page)
        after = _str(payload.get("last_id")) if payload.get("has_more") is True else None
        if not after or not page:
            return items, False
    return items, True


def normalize_project(data: dict) -> dict[str, Any]:
    return {
        "id": _str(data.get("id")),
        "name": _str(data.get("name"), 200),
        "status": _one_of(data.get("status"), PROJECT_STATUSES),
        "created_at": _timestamp(data.get("created_at")),
        "archived_at": _timestamp(data.get("archived_at")),
    }


async def list_projects(admin_key: str, *, include_archived: bool = False) -> tuple[list[dict], bool]:
    items, truncated = await _list_all(
        admin_key, "/v1/organization/projects", "projects", "projects:read",
        {"include_archived": "true" if include_archived else "false"},
    )  # fmt: skip
    return [p for p in (normalize_project(i) for i in items) if p["id"]], truncated


def normalize_api_key(data: dict) -> dict[str, Any]:
    owner = data.get("owner") if isinstance(data.get("owner"), dict) else {}
    return {
        "id": _str(data.get("id")),
        "name": _str(data.get("name"), 120),
        "redacted_value": _str(data.get("redacted_value"), 60),
        "status": _one_of(data.get("status"), KEY_STATUSES),
        "created_at": _timestamp(data.get("created_at")),
        "last_used_at": _timestamp(data.get("last_used_at")),
        "expires_at": _timestamp(data.get("expires_at")),
        "permissions": _str_list(data.get("permissions")),
        "project_id": _str(owner.get("id")),
        "project_name": _str(owner.get("name"), 200),
    }


def _keys_path(project_id: str) -> str:
    return f"/v1/organization/projects/{_checked_id(project_id, 'project')}/api_keys"


async def list_project_keys(admin_key: str, project_id: str) -> tuple[list[dict], bool]:
    items, truncated = await _list_all(admin_key, _keys_path(project_id), "project api keys", "project_api_keys:read")
    return [k for k in (normalize_api_key(i) for i in items) if k["id"]], truncated


async def create_project_key(
    admin_key: str, project_id: str, *, name: str, expires_at: datetime | None = None
) -> dict[str, Any]:
    """A new Project API key; its secret ``value`` is in this answer only."""
    body: dict[str, Any] = {"name": name[:120]}
    if expires_at is not None:
        body["expires_at"] = expires_at.astimezone(UTC).isoformat()
    data = await request(
        "POST", _keys_path(project_id), key=admin_key, action="create project api key",
        permission="project_api_keys:create", json_body=body, idempotent_create=True,
    )  # fmt: skip
    if not isinstance(data, dict) or not isinstance(data.get("value"), str):
        raise _error("invalid_response", "created key: no value")
    return {**normalize_api_key(data), "value": data["value"]}


async def revoke_project_key(admin_key: str, project_id: str, key_id: str) -> None:
    await request(
        "DELETE", f"{_keys_path(project_id)}/{_checked_id(key_id, 'API key')}", key=admin_key,
        action="revoke project api key", permission="project_api_keys:revoke",
    )  # fmt: skip


# ---------------------------------------------------------------------------
# Policies
# ---------------------------------------------------------------------------


def normalize_policy(data: dict) -> dict[str, Any]:
    return {
        "id": _str(data.get("id")),
        "name": _str(data.get("name"), 200),
        "description": _str(data.get("description"), 600),
        "state": _one_of(data.get("state"), POLICY_STATES),
        "current_version": _int(data.get("current_version")),
        "has_unpublished_changes": data.get("has_unpublished_changes") is True,
        "updated_at": _timestamp(data.get("updated_at")),
    }


async def list_policies(admin_key: str) -> tuple[list[dict], bool]:
    items, truncated = await _list_all(admin_key, "/v1/organization/policies", "policies", "policies:read")
    return [p for p in (normalize_policy(i) for i in items) if p["id"]], truncated


# ---------------------------------------------------------------------------
# Project API key routes: credits and models
# ---------------------------------------------------------------------------


async def get_credits(project_key: str) -> dict[str, Any]:
    payload = await request("GET", "/v1/credits", key=project_key, action="credits", project_key=True)
    data = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(data, dict):
        raise _error("invalid_response", "credits: no data")
    total, used = _usd(data.get("total_credits")) or 0.0, _usd(data.get("total_usage")) or 0.0
    return {"total_credits_usd": total, "total_usage_usd": used, "remaining_usd": round(total - used, 6)}


def normalize_model(data: dict) -> dict[str, Any]:
    pricing = data.get("pricing") if isinstance(data.get("pricing"), dict) else {}
    access = data.get("access") if isinstance(data.get("access"), dict) else {}
    return {
        "id": _str(data.get("id")),
        "name": _str(data.get("display_name"), 200) or _str(data.get("name"), 200),
        "context_length": _int(data.get("context_length")),
        "max_output_length": _int(data.get("max_output_length")),
        "input_modalities": _str_list(data.get("input_modalities"), 10),
        "supported_features": _str_list(data.get("supported_features")),
        "prompt_per_million": _price_per_million(pricing.get("prompt")),
        "completion_per_million": _price_per_million(pricing.get("completion")),
        "cached_input_per_million": _price_per_million(pricing.get("input_cache_read")),
        "is_ready": data.get("is_ready") is True,
        "available": access.get("available") is True and access.get("locked") is not True,
    }


async def list_models(project_key: str) -> list[dict]:
    payload = await request("GET", "/v1/models", key=project_key, action="models", project_key=True)
    return [m for m in (normalize_model(i) for i in _records(payload, "models")) if m["id"]]


# ---------------------------------------------------------------------------
# Summaries the console and the read tools share
# ---------------------------------------------------------------------------


def cost_series(days: list[str], cost_days: list[dict], group_by: str, names: dict[str, str] | None = None) -> dict:
    """Daily costs as the ``series`` shape (one series, or one per project or line item) and their total."""
    names = names or {}
    field = _COST_GROUP_FIELD.get(group_by)
    by_series: dict[str, dict[str, float]] = {}
    total = 0.0
    for bucket in cost_days:
        for result in bucket["results"]:
            key = (result.get(field) if field else None) or ("Cost (USD)" if field is None else "Other")
            per_day = by_series.setdefault(key, {})
            per_day[bucket["day"]] = per_day.get(bucket["day"], 0.0) + result["amount_usd"]
            total += result["amount_usd"]
    if not by_series:
        by_series = {"Cost (USD)": {}}
    ranked = sorted(by_series.items(), key=lambda item: -sum(item[1].values()))
    series = [
        {"name": names.get(key, key), "points": [{"x": day, "y": round(per_day.get(day, 0.0), 6)} for day in days]}
        for key, per_day in ranked
    ]
    return {"total_usd": round(total, 6), "series": series}


def usage_summary(usage_days: list[dict]) -> dict:
    """Usage per model as rows and a distribution of tokens, with the totals."""
    per_model: dict[str, dict[str, int]] = {}
    for bucket in usage_days:
        for result in bucket["results"]:
            model = result.get("model") or "unknown"
            row = per_model.setdefault(model, dict.fromkeys(_USAGE_FIELDS, 0))
            for field in _USAGE_FIELDS:
                row[field] += result[field]
    rows = sorted(
        (
            {
                "model": model,
                "requests": row["num_model_requests"],
                "input_tokens": row["input_tokens"],
                "cached_input_tokens": row["input_cached_tokens"],
                "output_tokens": row["output_tokens"],
                "total_tokens": row["input_tokens"] + row["output_tokens"],
            }
            for model, row in per_model.items()
        ),
        key=lambda r: -r["total_tokens"],
    )
    return {
        "total_requests": sum(r["requests"] for r in rows),
        "total_input_tokens": sum(r["input_tokens"] for r in rows),
        "total_cached_input_tokens": sum(r["cached_input_tokens"] for r in rows),
        "total_output_tokens": sum(r["output_tokens"] for r in rows),
        "columns": [
            {"key": "model", "label": "Model"},
            {"key": "requests", "label": "Requests", "kind": "number"},
            {"key": "input_tokens", "label": "Input tokens", "kind": "number"},
            {"key": "cached_input_tokens", "label": "Cached input tokens", "kind": "number"},
            {"key": "output_tokens", "label": "Output tokens", "kind": "number"},
        ],
        "rows": rows,
        "items": [{"label": r["model"], "value": r["total_tokens"]} for r in rows],
    }


def usage_series(days: list[str], usage_days: list[dict], metric: str) -> dict:
    """Daily usage as the ``series`` shape: input, cached input and output tokens, or requests."""
    fields = (
        [("Requests", "num_model_requests")]
        if metric == "requests"
        else [
            ("Input tokens", "input_tokens"),
            ("Cached input tokens", "input_cached_tokens"),
            ("Output tokens", "output_tokens"),
        ]
    )
    totals: dict[str, dict[str, int]] = {label: {} for label, _ in fields}
    for bucket in usage_days:
        for result in bucket["results"]:
            for label, field in fields:
                totals[label][bucket["day"]] = totals[label].get(bucket["day"], 0) + result[field]
    return {
        "series": [
            {"name": label, "points": [{"x": day, "y": totals[label].get(day, 0)} for day in days]}
            for label, _ in fields
        ]
    }


async def project_spend_limits(admin_key: str, project_ids: list[str]) -> dict[str, dict | None]:
    """The spend limit of each of the first ``_MAX_PROJECT_LIMITS`` projects, a few at a time."""
    gate = asyncio.Semaphore(_LIMIT_CONCURRENCY)

    async def _one(project_id: str) -> tuple[str, dict | None]:
        async with gate:
            return project_id, await get_spend_limit(admin_key, project_id)

    pairs = await asyncio.gather(*(_one(pid) for pid in project_ids[:_MAX_PROJECT_LIMITS]))
    return dict(pairs)


async def account_summary(admin_key: str) -> dict[str, Any]:
    """The organization, balance, monthly spend limit and month-to-date cost; a part the key may not read is
    ``None`` and its permission listed in ``missing_permissions``."""
    missing: list[str] = []

    async def _part(call, permission: str):
        try:
            return await call()
        except AbliterationError as exc:
            if exc.kind == "forbidden":
                missing.append(permission)
                return None
            raise

    organization, balance, limit, month = await asyncio.gather(
        _part(lambda: get_organization(admin_key), "organization:read"),
        _part(lambda: get_balance(admin_key), "billing:read"),
        _part(lambda: get_spend_limit(admin_key), "spend_limits:read"),
        _part(lambda: get_costs(admin_key, start_time=month_start()), "billing:read"),
    )
    month_to_date = round(sum(r["amount_usd"] for b in month[0] for r in b["results"]), 6) if month else None
    limit_amount = limit.get("amount_usd") if limit else None
    # 0 without a limit, so a gauge reading it draws an empty bar rather than an error; ``has_spend_limit`` tells.
    used = round(month_to_date / limit_amount * 100, 2) if month_to_date is not None and limit_amount else 0.0
    return {
        "organization": organization,
        **(balance or dict.fromkeys(("available_usd", "reserved_usd", "owed_usd", "standing_status"))),
        "has_spend_limit": limit_amount is not None,
        "spend_limit_usd": limit_amount,
        "spend_limit_alert_percent": limit.get("alert_threshold_percent") if limit else None,
        "month_to_date_usd": month_to_date,
        "spend_limit_used_percent": used,
        "missing_permissions": sorted(set(missing)),
    }


# ---------------------------------------------------------------------------
# Read tools (agents and the dashboard this integration ships)
# ---------------------------------------------------------------------------

_DAYS_SCHEMA = {
    "type": "integer",
    "minimum": 1,
    "maximum": MAX_DAYS,
    "default": 30,
    "description": f"How many days back, today included (1-{MAX_DAYS}).",
}


def _days(value: Any) -> int:
    try:
        return max(1, min(int(value), MAX_DAYS))
    except (TypeError, ValueError):
        return 30


def _answer(payload: dict) -> str:
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


def _tool_error(exc: AbliterationError) -> str:
    return f"Error: {exc.public_message}"


def build_tools(token: str, executor: CallableToolExecutor, **_kwargs: Any) -> list[ToolDefinition]:
    """Read tools on the Administration API, from the integration's Admin API key.

    Each answers JSON whose fields fit the dashboard shapes as they are
    (``series``, ``items``, ``columns`` + ``rows``, plain numbers), so the
    dashboard this integration ships, or one written by hand, draws them
    without a pipeline. None changes anything: every one is ``read_only``.
    """
    admin_key = (token or "").strip()
    if not admin_key:
        return []

    async def abliteration_get_account() -> str:
        try:
            return _answer(await account_summary(admin_key))
        except AbliterationError as exc:
            return _tool_error(exc)

    async def abliteration_get_daily_costs(days: int = 30, group_by: str = "total") -> str:
        if group_by not in COST_GROUPS:
            return f"Error: group_by is one of {', '.join(COST_GROUPS)}."
        start, day_list = window(_days(days))
        try:
            cost_days, truncated = await get_costs(admin_key, start_time=start, group_by=group_by)
            names: dict[str, str] = {}
            if group_by == "project":
                try:
                    projects, _ = await list_projects(admin_key, include_archived=True)
                    names = {p["id"]: p["name"] or p["id"] for p in projects}
                except AbliterationError:
                    names = {}  # Without projects:read, a project is named by its id.
        except AbliterationError as exc:
            return _tool_error(exc)
        return _answer(
            {**cost_series(day_list, cost_days, group_by, names), "days": len(day_list), "truncated": truncated}
        )

    async def abliteration_get_usage_by_model(days: int = 30) -> str:
        start, day_list = window(_days(days))
        try:
            usage_days, truncated = await get_usage(admin_key, start_time=start, by_model=True)
        except AbliterationError as exc:
            return _tool_error(exc)
        return _answer({**usage_summary(usage_days), "days": len(day_list), "truncated": truncated})

    async def abliteration_get_daily_usage(days: int = 30, metric: str = "tokens") -> str:
        if metric not in ("tokens", "requests"):
            return "Error: metric is 'tokens' or 'requests'."
        start, day_list = window(_days(days))
        try:
            usage_days, truncated = await get_usage(admin_key, start_time=start)
        except AbliterationError as exc:
            return _tool_error(exc)
        return _answer({**usage_series(day_list, usage_days, metric), "truncated": truncated})

    async def abliteration_list_projects(days: int = 30, include_archived: bool = False) -> str:
        start, _ = window(_days(days))
        try:
            projects, truncated = await list_projects(admin_key, include_archived=include_archived is True)
            cost_days, _ = await get_costs(admin_key, start_time=start, group_by="project")
            limits = await project_spend_limits(admin_key, [p["id"] for p in projects])
        except AbliterationError as exc:
            return _tool_error(exc)
        spent: dict[str, float] = {}
        for bucket in cost_days:
            for result in bucket["results"]:
                if result["project_id"]:
                    spent[result["project_id"]] = spent.get(result["project_id"], 0.0) + result["amount_usd"]
        rows = [
            {
                "id": p["id"],
                "name": p["name"],
                "status": p["status"],
                "cost_usd": round(spent.get(p["id"], 0.0), 6),
                "spend_limit_usd": (limits.get(p["id"]) or {}).get("amount_usd"),
                "created_at": p["created_at"],
            }
            for p in projects
        ]
        rows.sort(key=lambda r: -r["cost_usd"])
        return _answer({
            "columns": [
                {"key": "name", "label": "Project"},
                {"key": "status", "label": "Status"},
                {"key": "cost_usd", "label": f"Cost, last {_days(days)} days (USD)", "kind": "number"},
                {"key": "spend_limit_usd", "label": "Monthly spend limit (USD)", "kind": "number"},
            ],
            "rows": rows,
            "items": [{"label": r["name"] or r["id"], "value": r["cost_usd"]} for r in rows if r["cost_usd"]],
            "total": len(rows),
            "truncated": truncated,
        })  # fmt: skip

    async def abliteration_list_project_api_keys(project_id: str) -> str:
        if not is_valid_resource_id(project_id):
            return "Error: project_id is an Abliteration project id (letters, digits, '_' and '-')."
        try:
            keys, truncated = await list_project_keys(admin_key, project_id)
        except AbliterationError as exc:
            return _tool_error(exc)
        return _answer({
            "columns": [
                {"key": "name", "label": "Name"},
                {"key": "redacted_value", "label": "Key"},
                {"key": "status", "label": "Status"},
                {"key": "last_used_at", "label": "Last used", "kind": "date"},
                {"key": "expires_at", "label": "Expires", "kind": "date"},
            ],
            "rows": [{k: v for k, v in key.items() if k != "permissions"} for key in keys],
            "total": len(keys),
            "truncated": truncated,
        })  # fmt: skip

    async def abliteration_list_policies() -> str:
        try:
            policies, truncated = await list_policies(admin_key)
        except AbliterationError as exc:
            return _tool_error(exc)
        states: dict[str, int] = {}
        for policy in policies:
            states[policy["state"] or "unknown"] = states.get(policy["state"] or "unknown", 0) + 1
        return _answer({
            "columns": [
                {"key": "name", "label": "Policy"},
                {"key": "state", "label": "State"},
                {"key": "current_version", "label": "Version", "kind": "number"},
                {"key": "updated_at", "label": "Updated", "kind": "date"},
            ],
            "rows": policies,
            "items": [{"label": state, "value": count} for state, count in sorted(states.items())],
            "enforcing": states.get("enforcing", 0),
            "total": len(policies),
            "truncated": truncated,
        })  # fmt: skip

    no_args = {"type": "object", "properties": {}}
    tools = [
        (
            abliteration_get_account,
            "Read the Abliteration organization's account: prepaid balance (available, reserved, owed USD), "
            "standing, monthly spend limit, month-to-date cost and the share of the limit used (0 without a "
            "limit, has_spend_limit false). A part the "
            "Admin API key may not read is null and its permission is listed in missing_permissions.",
            no_args,
        ),
        (
            abliteration_get_daily_costs,
            "Read the Abliteration organization's cost per day (USD) over the last days, as series, in total "
            "or split per project or per line item, with the total of the window. Needs billing:read.",
            {
                "type": "object",
                "properties": {
                    "days": _DAYS_SCHEMA,
                    "group_by": {"type": "string", "enum": list(COST_GROUPS), "default": "total"},
                },
            },
        ),
        (
            abliteration_get_usage_by_model,
            "Read the Abliteration organization's completion usage per model over the last days: requests, "
            "input, cached input and output tokens (rows and a distribution of tokens), with the totals. "
            "Needs billing:read.",
            {"type": "object", "properties": {"days": _DAYS_SCHEMA}},
        ),
        (
            abliteration_get_daily_usage,
            "Read the Abliteration organization's completion usage per day over the last days, as series: "
            "input, cached input and output tokens, or requests. Needs billing:read.",
            {
                "type": "object",
                "properties": {
                    "days": _DAYS_SCHEMA,
                    "metric": {"type": "string", "enum": ["tokens", "requests"], "default": "tokens"},
                },
            },
        ),
        (
            abliteration_list_projects,
            "List the Abliteration organization's projects with their status, their cost over the last days "
            "and their monthly spend limit. Needs projects:read, billing:read and spend_limits:read.",
            {
                "type": "object",
                "properties": {
                    "days": _DAYS_SCHEMA,
                    "include_archived": {"type": "boolean", "default": False},
                },
            },
        ),
        (
            abliteration_list_project_api_keys,
            "List the API keys of one Abliteration project: name, masked value, status, last use and expiry "
            "(never a secret). Needs project_api_keys:read.",
            {
                "type": "object",
                "properties": {"project_id": {"type": "string", "maxLength": 200}},
                "required": ["project_id"],
            },
        ),
        (
            abliteration_list_policies,
            "List the Abliteration organization's policies with their state (draft, monitoring, enforcing, "
            "paused) and published version, and how many are in each state. Needs policies:read.",
            no_args,
        ),
    ]
    definitions = []
    for function, description, schema in tools:
        executor.register(function.__name__, function)  # type: ignore[arg-type]
        definitions.append(
            ToolDefinition(
                name=function.__name__,
                effects=Effects.READ,
                answers_data=True,
                description=description,
                input_schema=schema,
                source=_SOURCE,
                read_only=True,
            )
        )
    return definitions
