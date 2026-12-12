# SPDX-License-Identifier: Apache-2.0

"""Filigran AI Gateway integration - this platform's usage of a gateway, read as a customer.

The gateway the ``filigran_gateway`` LLM provider runs on (``app/llm/gateway_provider.py``)
answers each caller about its own calls (``/v1/me/usage/summary``, ``/v1/issuer/usage/summary``)
and lists the models it offers it (``/v1/models``). No gateway admin account is involved: the
gateway takes the issuer and the subject from the credential alone, so this client never names
either.

Two credentials, as the LLM provider has:

* by default, an XTM Suite JWT this platform signs (:func:`app.core.xtm_auth.issue_xtm_jwt`). The
  gateway admits it once an operator registered this platform's URL as a trusted issuer. Its
  ``sub`` is the person reading, the subject the LLM provider signs their calls with, so
  ``/v1/me`` is their own calls; the platform-wide read adds :data:`ISSUER_USAGE_SCOPE`;
* an API token (``gwt_...``) set in the integration. The gateway counts every call made with it as
  one subject, the token itself, so there is no per-person view.

A JWT reads usage only once a gateway operator enabled usage reads for this platform's trusted
issuer, which the gateway allows only for an issuer whose signing keys no other issuer shares;
until then the gateway answers ``403 policy_denied``, shown as ``usage_reads_off``. An API token
needs no such step.

The gateway URL decides who receives the platform's signed identity: whoever may edit it (an
admin, or a manager of a company-managed integration with the ``config`` tier) chooses where each
reader's JWT, and an admin's platform-wide one, are sent. Every JWT names that URL as its ``aud``,
so it cannot be replayed against another gateway.

The gateway URL is configuration, so every request connects through the pinned transport of the
integration base URL policy (``integrations.base_url_policy``), and only over https: a bearer is
never sent in the clear. A body is read in bounded raw chunks, an upstream failure is raised as
:class:`AIGatewayUsageError` whose ``public_message`` is a fixed sentence, and the gateway's own
wording only reaches the log.
"""

from __future__ import annotations

import json
import logging
from typing import Any

import httpx

from app.core.egress import egress_client
from app.integrations.base_url_policy import probe_transport
from app.integrations.http import PLATFORM_USER_AGENT

logger = logging.getLogger(__name__)

PROVIDER = "ai_gateway_usage"
#: The ``extra_config`` keys of the integration.
BASE_URL_FIELD = "base_url"
TOKEN_FIELD = "api_token"  # noqa: S105 - a field name, not a secret

#: The JWT ``scope`` the gateway asks of a platform-wide usage read. Signed only into the JWT of
#: that read (``api.v1.ai_gateway_usage._Gateway.bearer``), never into another this platform signs.
ISSUER_USAGE_SCOPE = "gateway:usage:issuer"

#: How the gateway words its ``policy_denied`` for an issuer without usage reads, and for a JWT
#: signed with a key another issuer publishes. Matched in the gateway's full ``error.message``.
_USAGE_READS_OFF = "usage reads are not enabled"
_SIGNING_KEY_SHARED = "publishes the key this token is signed with"


def _policy_refusal(message: str, *, platform_wide: bool) -> str:
    """Which of the gateway's ``policy_denied`` refusals a usage read met."""
    if _SIGNING_KEY_SHARED in message:
        return "signing_key_shared"
    if _USAGE_READS_OFF in message or not platform_wide:
        return "usage_reads_off"
    return "scope_refused"

_TIMEOUT = httpx.Timeout(30.0, connect=10.0)
_MAX_BODY_BYTES = 4 * 1024 * 1024

_PUBLIC_MESSAGES = {
    "refused": (
        "The AI Gateway refused this platform's identity. A gateway operator must register this "
        "platform's URL as a trusted issuer, or the API token set here is wrong, expired or revoked."
    ),
    "usage_reads_off": (
        "The AI Gateway does not let this platform read its usage yet. A gateway operator must enable "
        "usage reads for this platform's trusted issuer."
    ),
    "signing_key_shared": (
        "The AI Gateway refused this platform's usage read: another trusted issuer of the gateway "
        "publishes the key this platform signs with. Each platform needs signing keys of its own."
    ),
    "scope_refused": "The AI Gateway refused the platform-wide usage read: upgrade the gateway.",
    "unsupported": "This AI Gateway does not report usage to its callers yet. Upgrade the gateway.",
    "rate_limited": "The AI Gateway is rate limiting these requests. Try again in a minute.",
    "invalid_request": "The AI Gateway refused the request.",
    "unavailable": "The AI Gateway could not be reached. Try again later.",
    "invalid_response": "The AI Gateway sent an answer this page cannot read.",
}


class AIGatewayUsageError(Exception):
    """A call the gateway refused or could not answer.

    ``kind`` decides the HTTP status the page answers with; ``public_message`` is what the caller
    is shown. ``detail`` is for the log only. ``upstream_code`` and ``upstream_message`` are the
    gateway's own ``error.code`` and ``error.message``, read in full from its error body.
    """

    def __init__(
        self,
        kind: str,
        *,
        detail: str = "",
        upstream_code: str | None = None,
        upstream_message: str = "",
    ) -> None:
        self.kind = kind
        self.public_message = _PUBLIC_MESSAGES[kind]
        self.detail = detail
        self.upstream_code = upstream_code
        self.upstream_message = upstream_message
        super().__init__(self.public_message)


def _upstream_error(raw: bytes) -> tuple[str | None, str]:
    """The gateway's ``error.code`` and ``error.message``, or ``(None, "")`` from another body."""
    try:
        body = json.loads(raw)
    except (ValueError, RecursionError):
        return None, ""
    error = body.get("error") if isinstance(body, dict) else None
    if not isinstance(error, dict):
        return None, ""
    code, message = error.get("code"), error.get("message")
    return (code if isinstance(code, str) else None), (message[:2000] if isinstance(message, str) else "")


def normalize_base_url(value: Any) -> str | None:
    """The gateway's base URL from configuration text, or ``None``.

    https only, without credentials, query or fragment; a trailing ``/v1`` is dropped, as the LLM
    provider's URL may carry one.
    """
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        url = httpx.URL(value.strip())
    except (httpx.InvalidURL, ValueError):
        return None
    if url.scheme != "https" or not url.host or url.userinfo or url.query or url.fragment:
        return None
    base = str(url).rstrip("/")
    if base.endswith("/v1"):
        base = base[: -len("/v1")].rstrip("/")
    return base


# ---------------------------------------------------------------------------
# Transport
# ---------------------------------------------------------------------------


async def _read_capped(response: httpx.Response) -> bytes:
    encoding = (response.headers.get("content-encoding") or "identity").strip().lower()
    if encoding not in ("", "identity"):
        raise AIGatewayUsageError("invalid_response", detail=f"content-encoding {encoding[:40]!r}")
    chunks: list[bytes] = []
    total = 0
    async for chunk in response.aiter_raw():
        total += len(chunk)
        if total > _MAX_BODY_BYTES:
            raise AIGatewayUsageError("invalid_response", detail="body over the size cap")
        chunks.append(chunk)
    return b"".join(chunks)


async def _get(base_url: str, path: str, *, bearer: str, action: str, params: dict[str, Any] | None = None) -> Any:
    """``GET base_url + path`` and the parsed JSON body. ``path`` is always one of this module's."""
    headers = {
        "Accept": "application/json",
        "Accept-Encoding": "identity",
        "User-Agent": PLATFORM_USER_AGENT,
        "Authorization": f"Bearer {bearer}",
    }
    try:
        async with (
            egress_client(timeout=_TIMEOUT, follow_redirects=False, transport=probe_transport()) as client,
            client.stream("GET", f"{base_url}{path}", headers=headers, params=params) as response,
        ):
            raw = await _read_capped(response)
            status = response.status_code
    except AIGatewayUsageError:
        raise
    except (httpx.HTTPError, httpx.InvalidURL) as exc:
        raise AIGatewayUsageError("unavailable", detail=f"{action}: {type(exc).__name__}") from exc

    if status >= 300:
        upstream = repr(raw[:200].decode("utf-8", errors="replace"))
        logger.info("AI Gateway %s answered %s: %s", action, status, upstream)
        kind = {401: "refused", 403: "refused", 404: "unsupported", 429: "rate_limited"}.get(
            status, "invalid_request" if status == 400 else "unavailable"
        )
        code, message = _upstream_error(raw)
        raise AIGatewayUsageError(
            kind, detail=f"{action}: {status} {upstream}", upstream_code=code, upstream_message=message
        )
    try:
        return json.loads(raw)
    except (ValueError, RecursionError) as exc:
        raise AIGatewayUsageError("invalid_response", detail=f"{action}: not JSON") from exc


# ---------------------------------------------------------------------------
# Value hygiene - every field below is the gateway's, so it is typed on the way in
# ---------------------------------------------------------------------------


def _str(value: Any, limit: int = 300) -> str | None:
    return value[:limit] if isinstance(value, str) and value else None


def _int(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float) or not value >= 0:
        return None
    return float(value)


def _rows(data: Any, key: str) -> list[dict[str, Any]]:
    """The list under *key*; an answer without one is unreadable, never "none"."""
    rows = data.get(key) if isinstance(data, dict) else None
    if not isinstance(rows, list):
        raise AIGatewayUsageError("invalid_response", detail=f"no {key!r} list")
    return [row for row in rows if isinstance(row, dict)]


_COUNTS = ("requests", "errors", "input_tokens", "output_tokens", "cached_input_tokens", "cache_write_input_tokens")


def _usage(row: Any) -> dict[str, Any]:
    if not isinstance(row, dict):
        raise AIGatewayUsageError("invalid_response", detail="a usage slice is not an object")
    return {**{name: _int(row.get(name)) or 0 for name in _COUNTS}, "cost_usd": _number(row.get("cost_usd"))}


# ---------------------------------------------------------------------------
# Calls
# ---------------------------------------------------------------------------


async def get_usage_summary(base_url: str, bearer: str, *, platform_wide: bool, since: int) -> dict[str, Any]:
    """Inference calls since *since* (unix seconds): the bearer's own, or its whole issuer's.

    The bearer alone decides whose calls they are; the request carries only the window.
    """
    path = "/v1/issuer/usage/summary" if platform_wide else "/v1/me/usage/summary"
    try:
        data = await _get(base_url, path, bearer=bearer, action="usage summary", params={"from": since})
    except AIGatewayUsageError as exc:
        # A JWT the gateway verified, then refused (`policy_denied`): its key is published by
        # another issuer, usage reads are off for this platform's issuer, or the platform-wide read
        # lacks the scope. The gateway's code and full message tell them apart.
        if exc.upstream_code == "policy_denied":
            raise AIGatewayUsageError(
                _policy_refusal(exc.upstream_message, platform_wide=platform_wide),
                detail=exc.detail,
                upstream_code=exc.upstream_code,
                upstream_message=exc.upstream_message,
            ) from exc
        raise
    if not isinstance(data, dict):
        raise AIGatewayUsageError("invalid_response", detail="summary is not an object")
    return {
        "totals": _usage(data.get("totals")),
        "by_day": [{"day": _str(r.get("day"), 10) or "", **_usage(r)} for r in _rows(data, "by_day")],
        "by_model": [
            {"provider": _str(r.get("provider")), "model": _str(r.get("model")), **_usage(r)}
            for r in _rows(data, "by_model")
        ],
    }


async def list_models(base_url: str, bearer: str) -> list[dict[str, Any]]:
    """The models the gateway offers this bearer."""
    data = await _get(base_url, "/v1/models", bearer=bearer, action="models")
    models = []
    for row in _rows(data, "data"):
        model_id = _str(row.get("id"))
        if not model_id:
            continue
        types = row.get("types") if isinstance(row.get("types"), list) else [row.get("type")]
        default_for = row.get("default_for") if isinstance(row.get("default_for"), list) else []
        models.append(
            {
                "id": model_id,
                "provider": _str(row.get("owned_by")),
                "types": [t for t in types if isinstance(t, str)],
                "context_window": _int(row.get("context_window")),
                "default_for": [t for t in default_for if isinstance(t, str)],
                "deprecated": row.get("deprecated") is True,
                "retires_at": _str(row.get("retires_at"), 40),
                "replacement": _str(row.get("replacement")),
            }
        )
    return models
