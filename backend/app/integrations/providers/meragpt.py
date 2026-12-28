# SPDX-License-Identifier: Apache-2.0

"""MeraGPT integration - the catalog of a MeraGPT account and the requests its key made.

MeraGPT (https://meragpt.com) serves small models that each do one job: a
decision model on TypeSafe's System One API (``decider-1``), field extraction,
restyling, search fan-out. They are called with an ``mg-live-...`` API key on
``https://meragpt.com/v1``; the platform's MeraGPT LLM provider
(``app/llm/meragpt_provider.py``) runs on it, fed by this integration
(``services/meragpt_llm_provider.py``).

What this module reads, for the console (``api/v1/meragpt.py``), the read
tools and the dashboard the integration ships
(``app/data/integration_dashboards/meragpt.json``):

* the catalog, ``GET /v1/models`` (public): each model's task endpoint,
  context window, output cap, prices and availability, under its ``meragpt``
  block;
* one request, ``GET /v1/requests/{id}`` (the key's own): its model, status,
  latency, tokens and cost, never its text. A request id the key never made
  answers 404, an unknown key 401: looking up an id no request has is how the
  key is checked without spending anything (:func:`check_key`).

MeraGPT publishes no balance, usage or key-management API: spend is read in
its own dashboard (``https://meragpt.com/dashboard``).

Every call goes to the one fixed host through an ``egress_client`` (the
integration's relay route when the caller set it). A request id is validated
before it reaches a URL, a body is read in bounded raw chunks, and an upstream
failure is raised as :class:`MeraGPTError`, whose ``public_message`` is a fixed
sentence: MeraGPT's own wording only reaches the log.

API reference: https://meragpt.com/docs, https://meragpt.com/llms-full.txt
"""

from __future__ import annotations

import json
import logging
import re
import time
from typing import Any

import httpx

from app.core.egress import egress_client
from app.integrations.http import PLATFORM_USER_AGENT
from app.tools.base import CallableToolExecutor, ToolDefinition
from app.tools.effects import Effects

logger = logging.getLogger(__name__)

PROVIDER = "meragpt"
BASE_URL = "https://meragpt.com"
CONSOLE_URL = "https://meragpt.com/dashboard"

_SOURCE = "integration:meragpt"
_TIMEOUT = httpx.Timeout(20.0, connect=10.0)
#: A catalog of a few models, a request's metadata: well under this.
_MAX_BODY_BYTES = 2 * 1024 * 1024
#: The catalog is public and changes with a release: read once per process every few minutes.
_CATALOG_TTL_SECONDS = 300.0

REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,200}$")
#: An id no request carries: the key check looks it up (401: unknown key, 404: a key MeraGPT knows).
_KEY_CHECK_REQUEST_ID = "req_xtm_one_key_check"
#: The task endpoint of the decision models (no chat form).
DECISION_ENDPOINT = "/v1/systemone"


class MeraGPTError(Exception):
    """A call MeraGPT refused or could not answer.

    ``kind`` decides the HTTP status the console answers with; ``public_message``
    is what the caller is shown. ``detail`` is for the log only.
    """

    def __init__(self, kind: str, public_message: str, *, detail: str = "") -> None:
        super().__init__(public_message)
        self.kind = kind
        self.public_message = public_message
        self.detail = detail


_PUBLIC_MESSAGES = {
    "auth": "MeraGPT refused the integration's API key. Create one at meragpt.com/dashboard/keys and replace it in the Configuration tab.",
    "insufficient_credit": "The MeraGPT account has no credit left, or the key reached its spend limit. Top up at meragpt.com/dashboard/credits.",
    "forbidden": "The MeraGPT API key is not allowed to do this (its allowed models exclude it).",
    "not_found": "MeraGPT has no such request for this API key.",
    "rate_limited": "MeraGPT is at capacity for these requests. Try again in a minute.",
    "invalid_request": "MeraGPT refused the request.",
    "unavailable": "MeraGPT could not be reached. Try again later.",
    "invalid_response": "MeraGPT sent an answer this page cannot read.",
}


def _error(kind: str, detail: str = "") -> MeraGPTError:
    return MeraGPTError(kind, _PUBLIC_MESSAGES[kind], detail=detail)


def is_valid_request_id(value: str) -> bool:
    return bool(REQUEST_ID_RE.fullmatch(value or ""))


# ---------------------------------------------------------------------------
# Transport
# ---------------------------------------------------------------------------


def _upstream_message(body: bytes) -> str:
    """MeraGPT's error code and sentence, for the log only, quoted and truncated."""
    try:
        parsed = json.loads(body.decode("utf-8", errors="replace"))
        error = parsed.get("error") if isinstance(parsed, dict) else None
        text = (
            f"{error.get('code')}: {error.get('message')}"
            if isinstance(error, dict)
            else body[:200].decode("utf-8", errors="replace")
        )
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
    """Call ``BASE_URL + path`` and return the parsed JSON body.

    ``path`` is always built by this module from validated parts; ``key`` is
    ``None`` for the public catalog.
    """
    if not path.startswith("/v1/") or "//" in path or ".." in path:
        raise ValueError(f"unexpected MeraGPT path {path!r}")
    headers = {"Accept": "application/json", "Accept-Encoding": "identity", "User-Agent": PLATFORM_USER_AGENT}
    if key:
        headers["Authorization"] = f"Bearer {key.strip()}"
    try:
        async with (
            egress_client(timeout=_TIMEOUT, follow_redirects=False) as client,
            client.stream(method, f"{BASE_URL}{path}", headers=headers) as response,
        ):
            body = await _read_capped(response)
            status = response.status_code
            content_type = (response.headers.get("content-type") or "").lower()
    except MeraGPTError:
        raise
    except httpx.HTTPError as exc:
        raise _error("unavailable", f"{action}: {type(exc).__name__}") from exc

    if status >= 400:
        upstream = _upstream_message(body)
        logger.info("MeraGPT %s answered %s: %s", action, status, upstream)
        kind = {
            401: "auth",
            402: "insufficient_credit",
            403: "forbidden",
            404: "not_found",
            429: "rate_limited",
        }.get(status, "invalid_request" if status in (400, 413, 422) else "unavailable")
        raise _error(kind, f"{action}: {status} {upstream}")
    if "json" not in content_type:
        raise _error("invalid_response", f"{action}: content-type {content_type[:60]!r}")
    try:
        return json.loads(body)
    except ValueError as exc:
        raise _error("invalid_response", f"{action}: not JSON") from exc


# ---------------------------------------------------------------------------
# Value hygiene - every field below is MeraGPT's, so it is typed on the way in
# ---------------------------------------------------------------------------


def _str(value: Any, limit: int = 200) -> str | None:
    return value[:limit] if isinstance(value, str) and value else None


def _int(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def _dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _number(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int | float):
        return float(value) if value >= 0 else None
    if isinstance(value, str):
        # Native answers write a cost as "$0.0000075".
        try:
            number = float(value.strip().removeprefix("$"))
        except ValueError:
            return None
        return number if number >= 0 else None
    return None


# ---------------------------------------------------------------------------
# Catalog
# ---------------------------------------------------------------------------


def normalize_model(entry: Any, release_dates: dict[str, str] | None = None) -> dict[str, Any] | None:
    """One ``data`` entry of ``/v1/models``, typed; ``None`` for an entry with no usable id."""
    if not isinstance(entry, dict):
        return None
    model_id = _str(entry.get("id"))
    if not model_id or not REQUEST_ID_RE.fullmatch(model_id.replace(".", "_")):
        return None
    details = _dict(entry.get("meragpt"))
    pricing = _dict(details.get("pricing"))
    endpoint = _str(details.get("task_endpoint"), 80)
    return {
        "id": model_id,
        "name": _str(details.get("name")),
        "description": _str(details.get("description"), 600),
        "status": _str(details.get("status"), 40),
        "available": details.get("available") is not False,
        "context_window": _int(details.get("context_window")),
        # 0: the model writes no text (a decision returns probabilities).
        "max_output_tokens": _int(details.get("max_output_tokens")),
        "input_per_million": _number(pricing.get("input_usd_per_million_tokens")),
        "output_per_million": _number(pricing.get("output_usd_per_million_tokens")),
        "task_endpoint": endpoint,
        "kind": "decision" if endpoint == DECISION_ENDPOINT else "chat",
        "release_date": (release_dates or {}).get(model_id),
    }


def normalize_catalog(payload: Any) -> list[dict[str, Any]]:
    if not isinstance(payload, dict) or not isinstance(payload.get("data"), list):
        raise _error("invalid_response", "models: no data")
    release_dates = {
        m["name"]: m["release_date"][:10]
        for m in payload.get("models") or []
        if isinstance(m, dict) and isinstance(m.get("name"), str) and isinstance(m.get("release_date"), str)
    }
    models = [m for m in (normalize_model(e, release_dates) for e in payload["data"]) if m]
    return sorted(models, key=lambda m: m["id"])


_catalog: tuple[float, list[dict[str, Any]]] | None = None


async def list_models() -> list[dict[str, Any]]:
    """The catalog, read at most every ``_CATALOG_TTL_SECONDS`` (it is the same for every key)."""
    global _catalog
    if _catalog is not None and time.monotonic() - _catalog[0] < _CATALOG_TTL_SECONDS:
        return [dict(m) for m in _catalog[1]]
    models = normalize_catalog(await request("GET", "/v1/models", key=None, action="models"))
    _catalog = (time.monotonic(), models)
    return [dict(m) for m in models]


def forget_catalog() -> None:
    global _catalog
    _catalog = None


# ---------------------------------------------------------------------------
# Requests and the key
# ---------------------------------------------------------------------------


def normalize_request(payload: Any) -> dict[str, Any]:
    if not isinstance(payload, dict) or not _str(payload.get("id")):
        raise _error("invalid_response", "request: no id")
    usage = _dict(payload.get("usage"))
    detail = _dict(payload.get("detail"))
    blocks = detail.get("blocks")
    if not isinstance(blocks, list):
        blocks = []
    return {
        "id": _str(payload.get("id")),
        "model": _str(payload.get("model")),
        "status": _str(payload.get("status"), 40),
        "latency_ms": _number(payload.get("latency_ms")),
        "input_tokens": _int(usage.get("input_tokens")),
        "output_tokens": _int(usage.get("output_tokens")),
        "cost_usd": _number(usage.get("cost_usd")),
        "rewritten": _int(detail.get("rewritten")),
        "total": _int(detail.get("total")),
        "blocks": [
            {
                "index": _int(block.get("index")),
                "words": _int(block.get("words")),
                "status": _str(block.get("status"), 40),
                "reason": _str(block.get("reason"), 300),
            }
            for block in blocks[:500]
            if isinstance(block, dict)
        ],
    }


async def get_request(api_key: str, request_id: str) -> dict[str, Any]:
    """The metadata of one request the key made (never its text)."""
    if not is_valid_request_id(request_id):
        raise _error("not_found", "invalid request id")
    return normalize_request(await request("GET", f"/v1/requests/{request_id}", key=api_key, action="request"))


async def check_key(api_key: str) -> None:
    """Raise :class:`MeraGPTError` (``auth``) when MeraGPT does not know ``api_key``; spends nothing.

    Looks up an id no request carries: a known key gets 404, an unknown one 401.
    """
    try:
        await request("GET", f"/v1/requests/{_KEY_CHECK_REQUEST_ID}", key=api_key, action="key check")
    except MeraGPTError as exc:
        if exc.kind != "not_found":
            raise


# ---------------------------------------------------------------------------
# Summaries the read tools answer with (dashboard shapes)
# ---------------------------------------------------------------------------


_MODEL_COLUMNS = [
    {"key": "id", "label": "Model"},
    {"key": "name", "label": "Name"},
    {"key": "kind", "label": "Kind"},
    {"key": "status", "label": "Status"},
    {"key": "context_window", "label": "Context window", "kind": "number"},
    {"key": "max_output_tokens", "label": "Max output tokens", "kind": "number"},
    {"key": "input_per_million", "label": "Input USD / 1M tokens", "kind": "number"},
    {"key": "output_per_million", "label": "Output USD / 1M tokens", "kind": "number"},
    {"key": "task_endpoint", "label": "Task endpoint"},
    {"key": "release_date", "label": "Released", "kind": "date"},
]


def catalog_summary(models: list[dict[str, Any]]) -> dict[str, Any]:
    """The catalog as a table, distributions per model and counts, for the dashboard shapes as they are."""
    available = [m for m in models if m["available"]]
    priced_inputs = [m["input_per_million"] for m in available if m["input_per_million"] is not None]
    windows = [m["context_window"] for m in available if m["context_window"]]
    return {
        "columns": _MODEL_COLUMNS,
        "rows": [{c["key"]: m.get(c["key"]) for c in _MODEL_COLUMNS} for m in models],
        "total_models": len(models),
        "available_models": len(available),
        "decision_models": sum(1 for m in available if m["kind"] == "decision"),
        "chat_models": sum(1 for m in available if m["kind"] == "chat"),
        "lowest_input_per_million": min(priced_inputs) if priced_inputs else None,
        "largest_context_window": max(windows) if windows else None,
        "context_windows": {"items": [{"label": m["id"], "value": m["context_window"] or 0} for m in available]},
        "max_output_tokens": {"items": [{"label": m["id"], "value": m["max_output_tokens"] or 0} for m in available]},
        "input_prices": {"items": [{"label": m["id"], "value": m["input_per_million"] or 0} for m in available]},
        "output_prices": {"items": [{"label": m["id"], "value": m["output_per_million"] or 0} for m in available]},
        "kinds": {
            "items": [
                {"label": "Decision", "value": sum(1 for m in available if m["kind"] == "decision")},
                {"label": "Chat", "value": sum(1 for m in available if m["kind"] == "chat")},
            ]
        },
    }


# ---------------------------------------------------------------------------
# Read tools (agents and the dashboard this integration ships)
# ---------------------------------------------------------------------------


def _answer(payload: dict[str, Any]) -> str:
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


def _tool_error(exc: MeraGPTError) -> str:
    return f"Error: {exc.public_message}"


def build_tools(token: str, executor: CallableToolExecutor, **_kwargs: Any) -> list[ToolDefinition]:
    """Read tools on the MeraGPT API, from the integration's API key.

    The catalog answers JSON whose fields fit the dashboard shapes as they
    are (``columns`` + ``rows``, ``items`` under a named field, plain
    numbers), so the dashboard this integration ships draws it without a
    pipeline. None changes anything or spends credit: both are ``read_only``.
    """
    api_key = (token or "").strip()
    if not api_key:
        return []

    async def meragpt_list_models() -> str:
        try:
            return _answer(catalog_summary(await list_models()))
        except MeraGPTError as exc:
            return _tool_error(exc)

    async def meragpt_get_usage_record(request_id: str) -> str:
        try:
            return _answer(await get_request(api_key, (request_id or "").strip()))
        except MeraGPTError as exc:
            return _tool_error(exc)

    tools = [
        (
            meragpt_list_models,
            "List the MeraGPT models: what each does, whether it is a decision model (System One) or answers "
            "chat completions, its context window, output cap, USD prices per million input and output tokens "
            "and availability, with counts and per-model distributions.",
            {"type": "object", "properties": {}},
        ),
        (
            meragpt_get_usage_record,
            "Read one MeraGPT request this API key made, by the id MeraGPT answered with (its `id` or "
            "X-Request-Id header): model, status, latency, input and output tokens, cost in USD and, for a "
            "restyle, which paragraphs were rewritten. Never the request's text.",
            {
                "type": "object",
                "properties": {"request_id": {"type": "string", "maxLength": 200}},
                "required": ["request_id"],
            },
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
