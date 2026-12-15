# SPDX-License-Identifier: Apache-2.0

"""OVHcloud AI Endpoints integration - the model catalog behind the platform's OVHcloud AI Endpoints LLM provider.

OVHcloud AI Endpoints (https://www.ovhcloud.com/en/public-cloud/ai-endpoints/)
serves open models (gpt-oss, Qwen, Mistral, Llama, DeepSeek, embedding models)
from OVHcloud's European data centres behind one OpenAI-compatible API,
``https://oai.endpoints.kepler.ai.cloud.ovh.net/v1``, called with an AI
Endpoints API key (Public Cloud project > AI Endpoints > API keys) as a bearer
token. The platform's OVHcloud AI Endpoints LLM provider
(``app/llm/ovhcloud_ai_endpoints_provider.py``) runs on it, fed by this
integration (``services/ovhcloud_ai_endpoints_llm_provider.py``).

What this module reads, for the console (``api/v1/ovhcloud_ai_endpoints.py``),
the read tool and the dashboard the integration ships
(``app/data/integration_dashboards/ovhcloud_ai_endpoints.json``): the catalog,
``GET /v1/models``. Each entry carries its vendor (``owned_by``), its context
window (``context_length``), its output cap (``max_completion_tokens``) and its
USD prices per token (``pricing.prompt`` / ``pricing.completion``, strings).
The listing names no model type, so the kind is read from that shape
(``model_kind``, shared with the LLM provider): a model that writes text is a chat model, one that reads
text and writes none an embedding model, one with no text window at all
(speech, image, text-to-speech) something else.

The listing answers without a key, but a key sent with it is checked: an
unknown or revoked key is refused (401 / 403). That is how the key is checked
without spending anything (:func:`check_key`). OVHcloud publishes no balance,
usage or key-management API for AI Endpoints: the consumption per model is read
in the Public Cloud console (AI Endpoints > Metrics), and keys are created and
revoked there.

Every call goes to the one fixed host through an ``egress_client`` (the
integration's relay route when the caller set it), a body is read in bounded
raw chunks, and an upstream failure is raised as
:class:`OVHcloudAIEndpointsError`, whose ``public_message`` is a fixed
sentence: OVHcloud's own wording only reaches the log.

Docs: https://help.ovhcloud.com/csm/en-public-cloud-ai-endpoints-getting-started?id=kb_article_view&sysparm_article=KB0065401
"""

from __future__ import annotations

import json
import logging
import re
import time
from decimal import Decimal, InvalidOperation
from typing import Any

import httpx
from app.core.egress import egress_client
from app.integrations.http import PLATFORM_USER_AGENT
from app.llm.ovhcloud_ai_endpoints_provider import (API_HOST, BASE_URL,
                                                    PROVIDER, ModelKind,
                                                    model_kind)
from app.tools.base import CallableToolExecutor, ToolDefinition

logger = logging.getLogger(__name__)

__all__ = ["API_HOST", "BASE_URL", "PROVIDER", "ModelKind", "model_kind"]

CATALOG_URL = "https://www.ovhcloud.com/en/public-cloud/ai-endpoints/catalog/"

_SOURCE = "integration:ovhcloud_ai_endpoints"
_TIMEOUT = httpx.Timeout(20.0, connect=10.0)
#: The catalog of some thirty models is ~10 KB: anything a hundred times that is not one.
_MAX_BODY_BYTES = 2 * 1024 * 1024
#: The catalog is the same for every key and changes with a release: read once per process every few minutes.
_CATALOG_TTL_SECONDS = 300.0

#: The shape of an AI Endpoints model id (``gpt-oss-120b``, ``Meta-Llama-3_3-70B-Instruct``,
#: ``Qwen3.5-397B-A17B``). An entry with any other id is dropped.
MODEL_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,199}$")


class OVHcloudAIEndpointsError(Exception):
    """A call OVHcloud AI Endpoints refused or could not answer.

    ``kind`` decides the HTTP status the console answers with; ``public_message``
    is what the caller is shown. ``detail`` is for the log only.
    """

    def __init__(self, kind: str, public_message: str, *, detail: str = "") -> None:
        super().__init__(public_message)
        self.kind = kind
        self.public_message = public_message
        self.detail = detail


_PUBLIC_MESSAGES = {
    "auth": (
        "OVHcloud AI Endpoints refused the integration's API key. Create one in the Public Cloud console "
        "(AI Endpoints > API keys) and replace it in the Configuration tab."
    ),
    "not_found": "OVHcloud AI Endpoints has no such resource.",
    "rate_limited": "OVHcloud AI Endpoints is rate limiting these requests. Try again in a minute.",
    "invalid_request": "OVHcloud AI Endpoints refused the request.",
    "unavailable": "OVHcloud AI Endpoints could not be reached. Try again later.",
    "invalid_response": "OVHcloud AI Endpoints sent an answer this page cannot read.",
}


def _error(kind: str, detail: str = "") -> OVHcloudAIEndpointsError:
    return OVHcloudAIEndpointsError(kind, _PUBLIC_MESSAGES[kind], detail=detail)


def is_valid_model_id(value: str) -> bool:
    return bool(MODEL_ID_RE.fullmatch(value or "")) and ".." not in value


# ---------------------------------------------------------------------------
# Transport
# ---------------------------------------------------------------------------


def _upstream_message(body: bytes) -> str:
    """OVHcloud's error code and sentence, for the log only, quoted and truncated."""
    try:
        parsed = json.loads(body.decode("utf-8", errors="replace"))
        error = parsed.get("error") if isinstance(parsed, dict) else None
        if isinstance(error, dict):
            text = f"{error.get('code')}: {error.get('message')}"
        elif isinstance(parsed, dict) and "message" in parsed:
            text = str(parsed.get("message"))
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


async def request(method: str, path: str, *, key: str | None, action: str) -> Any:
    """Call ``API_HOST + path`` and return the parsed JSON body.

    ``path`` is always built by this module; ``key`` is ``None`` for an
    anonymous read of the catalog.
    """
    if not path.startswith("/v1/") or "//" in path or ".." in path:
        raise ValueError(f"unexpected OVHcloud AI Endpoints path {path!r}")
    headers = {"Accept": "application/json", "Accept-Encoding": "identity", "User-Agent": PLATFORM_USER_AGENT}
    if key:
        headers["Authorization"] = f"Bearer {key.strip()}"
    try:
        async with (
            egress_client(timeout=_TIMEOUT, follow_redirects=False) as client,
            client.stream(method, f"{API_HOST}{path}", headers=headers) as response,
        ):
            body = await _read_capped(response)
            status = response.status_code
            content_type = (response.headers.get("content-type") or "").lower()
    except OVHcloudAIEndpointsError:
        raise
    except httpx.HTTPError as exc:
        raise _error("unavailable", f"{action}: {type(exc).__name__}") from exc

    if status >= 400:
        upstream = _upstream_message(body)
        logger.info("OVHcloud AI Endpoints %s answered %s: %s", action, status, upstream)
        # A revoked or unknown key answers 403 ("Authentication Failed"), not 401.
        kind = {401: "auth", 403: "auth", 404: "not_found", 429: "rate_limited"}.get(
            status, "invalid_request" if status in (400, 413, 422) else "unavailable"
        )
        raise _error(kind, f"{action}: {status} {upstream}")
    if "json" not in content_type:
        raise _error("invalid_response", f"{action}: content-type {content_type[:60]!r}")
    try:
        return json.loads(body)
    except ValueError as exc:
        raise _error("invalid_response", f"{action}: not JSON") from exc


# ---------------------------------------------------------------------------
# Value hygiene - every field below is OVHcloud's, so it is typed on the way in
# ---------------------------------------------------------------------------


def _str(value: Any, limit: int = 200) -> str | None:
    return value[:limit] if isinstance(value, str) and value else None


def _int(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def _dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _price_per_million(value: Any) -> float | None:
    """A per-token USD price string (``"0.00000009"``) as USD per million tokens."""
    if isinstance(value, bool) or not isinstance(value, str | int | float):
        return None
    try:
        price = Decimal(str(value))
    except InvalidOperation:
        return None
    if not price.is_finite() or price < 0:
        return None
    return float(price * 1_000_000)


# ---------------------------------------------------------------------------
# Catalog
# ---------------------------------------------------------------------------


def normalize_model(entry: Any) -> dict[str, Any] | None:
    """One ``data`` entry of ``/v1/models``, typed; ``None`` for an entry with no usable id."""
    if not isinstance(entry, dict):
        return None
    model_id = _str(entry.get("id"))
    if not model_id or not is_valid_model_id(model_id):
        return None
    pricing = _dict(entry.get("pricing"))
    context_length = _int(entry.get("context_length")) or None
    max_output = _int(entry.get("max_completion_tokens")) or None
    created = _int(entry.get("created"))
    kind = model_kind(context_length, max_output)
    return {
        "id": model_id,
        "owned_by": _str(entry.get("owned_by"), 120),
        "kind": kind,
        "context_window": context_length,
        "max_output_tokens": max_output,
        "input_per_million": _price_per_million(pricing.get("prompt")),
        # An embedding model writes nothing: no output price to show.
        "output_per_million": _price_per_million(pricing.get("completion")) if kind == "chat" else None,
        "created": time.strftime("%Y-%m-%d", time.gmtime(created)) if created else None,
    }


def normalize_catalog(payload: Any) -> list[dict[str, Any]]:
    if not isinstance(payload, dict) or not isinstance(payload.get("data"), list):
        raise _error("invalid_response", "models: no data")
    models = [m for m in (normalize_model(e) for e in payload["data"]) if m]
    return sorted(models, key=lambda m: m["id"].lower())


_catalog: tuple[float, list[dict[str, Any]]] | None = None


async def list_models(api_key: str | None = None) -> list[dict[str, Any]]:
    """The catalog, read at most every ``_CATALOG_TTL_SECONDS`` (it is the same for every key).

    Read with ``api_key`` when there is one: OVHcloud rate-limits anonymous
    calls to a few per minute.
    """
    global _catalog
    if _catalog is not None and time.monotonic() - _catalog[0] < _CATALOG_TTL_SECONDS:
        return [dict(m) for m in _catalog[1]]
    models = normalize_catalog(await request("GET", "/v1/models", key=api_key, action="models"))
    _catalog = (time.monotonic(), models)
    return [dict(m) for m in models]


def forget_catalog() -> None:
    global _catalog
    _catalog = None


async def check_key(api_key: str) -> None:
    """Raise :class:`OVHcloudAIEndpointsError` (``auth``) when OVHcloud refuses ``api_key``; spends nothing.

    The catalog answers without a key, but checks one that is sent: an unknown
    or revoked key is refused there.
    """
    normalize_catalog(await request("GET", "/v1/models", key=api_key, action="key check"))


# ---------------------------------------------------------------------------
# Summary the read tool answers with (dashboard shapes)
# ---------------------------------------------------------------------------


_MODEL_COLUMNS = [
    {"key": "id", "label": "Model"},
    {"key": "owned_by", "label": "Vendor"},
    {"key": "kind", "label": "Kind"},
    {"key": "context_window", "label": "Context window", "kind": "number"},
    {"key": "max_output_tokens", "label": "Max output tokens", "kind": "number"},
    {"key": "input_per_million", "label": "Input USD / 1M tokens", "kind": "number"},
    {"key": "output_per_million", "label": "Output USD / 1M tokens", "kind": "number"},
    {"key": "created", "label": "Added", "kind": "date"},
]

_KIND_LABELS: dict[ModelKind, str] = {"chat": "Chat", "embedding": "Embedding", "other": "Speech, image or other"}


def catalog_summary(models: list[dict[str, Any]]) -> dict[str, Any]:
    """The catalog as a table, distributions per model and counts, for the dashboard shapes as they are."""
    chat = [m for m in models if m["kind"] == "chat"]
    text = [m for m in models if m["kind"] != "other"]
    priced_inputs = [m["input_per_million"] for m in chat if m["input_per_million"]]
    windows = [m["context_window"] for m in chat if m["context_window"]]
    vendors: dict[str, int] = {}
    for model in models:
        vendor = model["owned_by"] or "Unknown"
        vendors[vendor] = vendors.get(vendor, 0) + 1
    return {
        "columns": _MODEL_COLUMNS,
        "rows": [{c["key"]: m.get(c["key"]) for c in _MODEL_COLUMNS} for m in models],
        "total_models": len(models),
        "chat_models": len(chat),
        "embedding_models": sum(1 for m in models if m["kind"] == "embedding"),
        "lowest_input_per_million": min(priced_inputs) if priced_inputs else None,
        "largest_context_window": max(windows) if windows else None,
        "context_windows": {"items": [{"label": m["id"], "value": m["context_window"] or 0} for m in text]},
        "max_output_tokens": {"items": [{"label": m["id"], "value": m["max_output_tokens"] or 0} for m in chat]},
        "input_prices": {"items": [{"label": m["id"], "value": m["input_per_million"] or 0} for m in text]},
        "output_prices": {"items": [{"label": m["id"], "value": m["output_per_million"] or 0} for m in chat]},
        "kinds": {
            "items": [
                {"label": label, "value": sum(1 for m in models if m["kind"] == kind)}
                for kind, label in _KIND_LABELS.items()
            ]
        },
        "vendors": {
            "items": [{"label": v, "value": n} for v, n in sorted(vendors.items(), key=lambda i: (-i[1], i[0]))]
        },
    }


# ---------------------------------------------------------------------------
# Read tool (agents and the dashboard this integration ships)
# ---------------------------------------------------------------------------


def build_tools(token: str, executor: CallableToolExecutor, **_kwargs: Any) -> list[ToolDefinition]:
    """The read tool on the AI Endpoints catalog, from the integration's API key.

    It answers JSON whose fields fit the dashboard shapes as they are
    (``columns`` + ``rows``, ``items`` under a named field, plain numbers), so
    the dashboard this integration ships draws it without a pipeline. It
    changes nothing and spends nothing: ``read_only``.
    """
    api_key = (token or "").strip()
    if not api_key:
        return []

    async def ovhcloud_ai_endpoints_list_models() -> str:
        try:
            summary = catalog_summary(await list_models(api_key))
        except OVHcloudAIEndpointsError as exc:
            return f"Error: {exc.public_message}"
        return json.dumps(summary, ensure_ascii=False, separators=(",", ":"))

    executor.register(ovhcloud_ai_endpoints_list_models.__name__, ovhcloud_ai_endpoints_list_models)
    return [
        ToolDefinition(
            name=ovhcloud_ai_endpoints_list_models.__name__,
            description=(
                "List the OVHcloud AI Endpoints models: each model's vendor, kind (chat, embedding, or speech, "
                "image and other), context window, output cap and USD prices per million input and output tokens, "
                "with counts and per-model distributions."
            ),
            input_schema={"type": "object", "properties": {}},
            source=_SOURCE,
            read_only=True,
        )
    ]
