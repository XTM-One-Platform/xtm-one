# Copyright (c) 2025-2026 Filigran SAS
#
# This file is part of the XTM One Enterprise Edition ("EE") and is
# licensed under the XTM One Enterprise Edition License (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://github.com/XTM-One-Platform/xtm-one/blob/main/LICENSE
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.

"""The Anthropic Messages API of the LLM proxy (Claude Code compatibility).

Claude Code requires the Anthropic Messages API format (``/v1/messages``)
with ``anthropic-beta`` and ``anthropic-version`` headers forwarded.
These endpoints act as a raw HTTP pass-through to the Anthropic API,
authenticating with the platform API key (``fcp-...``) and forwarding
the request/response without transformation.

The module is that API's adapter: the key, the gates, the metering and the
trace are the proxy's own (``app.api.v1.llm_proxy``).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from collections.abc import AsyncIterator
from typing import Any

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import Response, StreamingResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import require_ai_enabled
from app.api.v1.llm_proxy import (
    _authenticate_api_key,
    _end_abandoned_stream,
    _refuse_unless_chat_enabled,
    _track_model_usage,
)
from app.core.database import get_db, release_db_connection_before_loop
from app.core.utils import format_exception_message
from app.llm.attribution import config_metadata
from app.llm.provider_access import provider_routing
from app.llm.router import select_provider_configs
from app.models.llm_config import LLMProviderConfig
from app.services.api_key_access import require_model_access
from app.services.langfuse_tracing import build_trace_input, trace_llm_call
from app.services.langfuse_tracing import end_trace as _end_langfuse_trace
from app.services.vault import reveal_field

logger = logging.getLogger(__name__)
router = APIRouter()

ANTHROPIC_API_BASE = "https://api.anthropic.com"
_ANTHROPIC_FORWARD_HEADERS = ("anthropic-beta", "anthropic-version")
_ANTHROPIC_TIMEOUT = httpx.Timeout(300.0, connect=10.0)
_ANTHROPIC_COUNT_TOKENS_TIMEOUT = httpx.Timeout(30.0, connect=10.0)


class _AnthropicSseTally:
    """What a streamed Anthropic Messages response has said so far, read off
    the raw SSE bytes the ``/v1/messages`` pass-through pipes along: its text
    and its usage.

    ``message_start`` carries the prompt side (input, cache write and read);
    each ``message_delta`` carries the output count so far, cumulative (the
    streaming docs: "The token counts shown in the usage field of the
    message_delta event are cumulative"), so the latest one wins and the counts
    are never added up - the rule of the provider's ``_StreamUsageAccumulator``.
    """

    __slots__ = (
        "_line_buf",
        "cache_creation_tokens",
        "cache_read_tokens",
        "input_tokens",
        "output_tokens",
        "text_parts",
    )

    def __init__(self) -> None:
        self._line_buf = b""
        self.text_parts: list[str] = []
        self.input_tokens = 0
        self.output_tokens = 0
        self.cache_creation_tokens = 0
        self.cache_read_tokens = 0

    def feed(self, raw_chunk: bytes) -> None:
        self._line_buf += raw_chunk
        while b"\n" in self._line_buf:
            line, self._line_buf = self._line_buf.split(b"\n", 1)
            line_str = line.decode("utf-8", errors="replace").strip()
            if not line_str.startswith("data: "):
                continue
            data_str = line_str[6:]
            if data_str == "[DONE]":
                continue
            try:
                evt = json.loads(data_str)
            except (json.JSONDecodeError, ValueError):
                continue
            evt_type = evt.get("type", "")
            if evt_type == "message_start":
                u = evt.get("message", {}).get("usage", {})
                self.input_tokens += u.get("input_tokens", 0)
                self.cache_creation_tokens += u.get("cache_creation_input_tokens", 0)
                self.cache_read_tokens += u.get("cache_read_input_tokens", 0)
                # The initial output count; every ``message_delta`` replaces it.
                output_tokens = u.get("output_tokens")
                if output_tokens is not None:
                    self.output_tokens = output_tokens
            elif evt_type == "message_delta":
                output_tokens = evt.get("usage", {}).get("output_tokens")
                if output_tokens is not None:
                    self.output_tokens = output_tokens
            elif evt_type == "content_block_delta":
                delta = evt.get("delta", {})
                if delta.get("type") == "text_delta":
                    self.text_parts.append(delta.get("text", ""))

    def text(self) -> str | None:
        return "".join(self.text_parts) or None

    def usage(self) -> dict[str, int] | None:
        if not (self.input_tokens or self.output_tokens or self.cache_creation_tokens or self.cache_read_tokens):
            return None
        return {
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "cache_creation_input_tokens": self.cache_creation_tokens,
            "cache_read_input_tokens": self.cache_read_tokens,
        }


async def _get_anthropic_config(
    db: AsyncSession, model_id: str | None = None, *, user_id: object = None
) -> LLMProviderConfig:
    """The Anthropic config that serves a pass-through request.

    Several Anthropic configs may exist (an env-seeded row plus a UI-created
    one, for instance), so the row is chosen by ``choose_provider_config`` rather
    than read as the only one: ``scalar_one_or_none()`` raised on the second
    row and turned every pass-through request into a 500.

    Chosen among the configs *user_id* may use, their team's first: a
    caller none of them serves is told it is a matter of access (403), which
    an administrator can grant, not of a missing provider.
    """
    result = await db.execute(select_provider_configs().where(LLMProviderConfig.provider == "anthropic"))
    configs = list(result.scalars().all())
    routing = await provider_routing(db, user_id, configs)
    if routing.is_reserved(model_id):
        raise HTTPException(status_code=403, detail=routing.reserved_model_message(model_id or ""))
    config: LLMProviderConfig | None = routing.choose("anthropic", model_id)
    if not config:
        if configs or routing.audience.ai_disabled:
            raise HTTPException(status_code=403, detail=routing.no_usable_message())
        raise HTTPException(
            status_code=503,
            detail="No Anthropic provider configured. An admin must add an "
            "Anthropic API key in Settings > AI and models > Models.",
        )
    return config


def _build_anthropic_headers(request: Request, api_key: str) -> dict[str, str]:
    """Build headers for forwarding to the Anthropic API.

    Includes the platform API key and forwards ``anthropic-beta`` and
    ``anthropic-version`` from the incoming request (required by Claude Code
    for feature negotiation).
    """
    headers: dict[str, str] = {
        "x-api-key": api_key,
        "content-type": "application/json",
    }
    for name in _ANTHROPIC_FORWARD_HEADERS:
        if value := request.headers.get(name):
            headers[name] = value
    return headers


def _anthropic_response(
    resp: httpx.Response,
    media_type: str = "application/json",
) -> Response:
    """Build a FastAPI Response from an upstream Anthropic HTTP response.

    Forwards the ``request-id`` header when present (useful for debugging).
    """
    response_headers: dict[str, str] = {}
    if request_id := resp.headers.get("request-id"):
        response_headers["request-id"] = request_id
    return Response(
        content=resp.content,
        status_code=resp.status_code,
        headers=response_headers,
        media_type=resp.headers.get("content-type", media_type),
    )


@router.post("/messages")
async def proxy_anthropic_messages(
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> Response:
    """Anthropic Messages API pass-through for Claude Code compatibility.

    Accepts requests in Anthropic Messages format, authenticates with the
    platform API key (``fcp-...``), and forwards to the Anthropic API with
    ``anthropic-beta`` and ``anthropic-version`` headers preserved.

    Both streaming (``stream: true``) and non-streaming modes are supported.
    Responses are returned as-is from Anthropic without transformation.
    """
    user = await _authenticate_api_key(request, db)
    # A raw model pass-through: no agent for a restricted key to reach.
    require_model_access(user)

    # See ``proxy_chat_completions`` — the Anthropic pass-through is the
    # other "OpenAI-equivalent" backdoor and must enforce the same gate.
    await _refuse_unless_chat_enabled(db)

    body = await request.body()

    body_json: dict[str, Any] | None = None
    try:
        body_json = json.loads(body)
        is_stream = body_json.get("stream", False)
        requested_model = body_json.get("model")
    except (json.JSONDecodeError, AttributeError):
        is_stream = False
        requested_model = None

    anthropic_config = await _get_anthropic_config(
        db,
        requested_model if isinstance(requested_model, str) else None,
        user_id=str(user.id),
    )
    headers = _build_anthropic_headers(request, await reveal_field(anthropic_config, "api_key_enc") or "")

    # ── Quota enforcement ────────────────────────────────────────────────
    from app.services.quota import (
        QuotaExceededError,
        check_llm_proxy_quota,
        seconds_until_period_reset,
    )

    try:
        await check_llm_proxy_quota(db, user.id, requested_model)
    except QuotaExceededError as exc:
        raise HTTPException(
            status_code=429,
            detail=str(exc),
            headers={"Retry-After": str(seconds_until_period_reset(exc.period))},
        ) from exc

    trace_input = None
    if body_json:
        msgs = body_json.get("messages", [])
        if msgs:
            sys_prompt = body_json.get("system")
            if isinstance(sys_prompt, list):
                # Anthropic supports system as list of content blocks; join text parts.
                sys_prompt = "\n".join(p.get("text", "") for p in sys_prompt if isinstance(p, dict))
            trace_input = build_trace_input(
                messages=msgs,
                system_prompt=sys_prompt if isinstance(sys_prompt, str) else None,
                tools=body_json.get("tools"),
            )

    trace_ctx = await trace_llm_call(
        db,
        name="anthropic-messages-proxy",
        user_id=str(user.id),
        source="llm-proxy",
        model=requested_model,
        input_data=trace_input,
        metadata={
            # The type is right by construction (this endpoint only ever calls
            # the Anthropic API); the config says whose key it used.
            "provider": "anthropic",
            "llm_provider": "anthropic",
            **config_metadata(anthropic_config),
            "stream": is_stream,
            "pass_through": True,
        },
    )

    await _track_model_usage(requested_model or "anthropic-unknown", user_id=str(user.id))

    url = f"{ANTHROPIC_API_BASE}/v1/messages"

    if is_stream:
        client = httpx.AsyncClient(timeout=_ANTHROPIC_TIMEOUT)
        try:
            upstream = await client.send(
                client.build_request("POST", url, headers=headers, content=body),
                stream=True,
            )
        except httpx.TimeoutException as exc:
            await client.aclose()
            _end_langfuse_trace(trace_ctx, error="Anthropic API timeout")
            raise HTTPException(status_code=504, detail="Anthropic API timeout") from exc
        except Exception as exc:
            await client.aclose()
            _end_langfuse_trace(trace_ctx, error=str(exc))
            logger.error("Anthropic API error: %s", format_exception_message(exc), exc_info=True)
            raise HTTPException(status_code=502, detail="Anthropic API error. Please try again.") from exc

        if upstream.status_code != 200:
            error_body = await upstream.aread()
            await upstream.aclose()
            await client.aclose()
            _end_langfuse_trace(trace_ctx, error=f"HTTP {upstream.status_code}")
            return Response(
                content=error_body,
                status_code=upstream.status_code,
                media_type="application/json",
            )

        async def _pipe_stream() -> AsyncIterator[bytes]:
            """Pipe SSE bytes through while extracting usage from Anthropic events.

            Anthropic streaming sends ``message_start`` with
            ``message.usage.input_tokens`` and ``message_delta`` events with
            the cumulative ``usage.output_tokens``.  We parse these on-the-fly
            so Langfuse gets accurate token counts.
            """
            tally = _AnthropicSseTally()
            # The bytes being handed to the client and not read yet: a client
            # that leaves at that ``yield`` still leaves their usage behind.
            unread = b""
            ended = False
            try:
                async for raw_chunk in upstream.aiter_bytes():
                    unread = raw_chunk
                    yield raw_chunk
                    unread = b""
                    tally.feed(raw_chunk)
                ended = True
                _end_langfuse_trace(
                    trace_ctx,
                    output=tally.text(),
                    model=requested_model,
                    usage=tally.usage(),
                )
            except Exception as exc:
                _end_langfuse_trace(trace_ctx, error=str(exc), usage=tally.usage())
            except (GeneratorExit, asyncio.CancelledError) as exc:
                # Metered before the request was forwarded: only the trace.
                if not ended:
                    with contextlib.suppress(Exception):
                        tally.feed(unread)
                    _end_abandoned_stream(
                        trace_ctx,
                        exc,
                        output=tally.text(),
                        model=requested_model,
                        usage=tally.usage(),
                    )
                raise
            finally:
                await upstream.aclose()
                await client.aclose()

        # Return the pooled DB connection before the streamed pass-through:
        # ``_pipe_stream`` only uses its own httpx client and never touches the
        # request ``db`` again, so holding it here would pin one main-pool
        # connection per in-flight Anthropic stream (used by Claude Code).
        await release_db_connection_before_loop(db)
        return StreamingResponse(
            _pipe_stream(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    # Non-streaming pass-through: release the pooled DB connection before
    # the upstream Anthropic call (used by Claude Code with stream=false) —
    # the generation can take minutes and nothing below touches the request
    # ``db`` again (usage tracking opens its own session).
    await release_db_connection_before_loop(db)
    try:
        async with httpx.AsyncClient(timeout=_ANTHROPIC_TIMEOUT) as client:
            resp = await client.post(url, headers=headers, content=body)
    except httpx.TimeoutException as exc:
        _end_langfuse_trace(trace_ctx, error="Anthropic API timeout")
        raise HTTPException(status_code=504, detail="Anthropic API timeout") from exc
    except Exception as exc:
        _end_langfuse_trace(trace_ctx, error=str(exc))
        logger.error("Anthropic API error: %s", format_exception_message(exc), exc_info=True)
        raise HTTPException(status_code=502, detail="Anthropic API error. Please try again.") from exc

    if resp.status_code == 200:
        output_text = None
        usage_dict = None
        resp_model = requested_model
        try:
            resp_json = resp.json()
            content_blocks = resp_json.get("content", [])
            text_parts = [b.get("text", "") for b in content_blocks if b.get("type") == "text"]
            if text_parts:
                output_text = "".join(text_parts)
            u = resp_json.get("usage", {})
            if u:
                usage_dict = {
                    "input_tokens": u.get("input_tokens", 0),
                    "output_tokens": u.get("output_tokens", 0),
                    "cache_creation_input_tokens": u.get("cache_creation_input_tokens", 0),
                    "cache_read_input_tokens": u.get("cache_read_input_tokens", 0),
                }
            resp_model = resp_json.get("model", requested_model)
        except (json.JSONDecodeError, AttributeError, KeyError):
            pass  # non-critical: trace proceeds with defaults if parsing fails
        _end_langfuse_trace(
            trace_ctx,
            output=output_text,
            model=resp_model,
            usage=usage_dict,
        )
    else:
        _end_langfuse_trace(trace_ctx, error=f"HTTP {resp.status_code}")

    return _anthropic_response(resp)


@router.post("/messages/count_tokens")
async def proxy_anthropic_count_tokens(
    request: Request,
    db: AsyncSession = Depends(get_db),
    _ai_gate: None = Depends(require_ai_enabled),
) -> Response:
    """Anthropic token counting pass-through for Claude Code compatibility.

    Forwards requests to Anthropic's ``/v1/messages/count_tokens`` endpoint
    with ``anthropic-beta`` and ``anthropic-version`` headers preserved.
    """
    user = await _authenticate_api_key(request, db)
    require_model_access(user)
    body = await request.body()
    requested_model = None
    with contextlib.suppress(json.JSONDecodeError, AttributeError, UnicodeDecodeError):
        requested_model = json.loads(body).get("model")
    anthropic_config = await _get_anthropic_config(
        db,
        requested_model if isinstance(requested_model, str) else None,
        user_id=str(user.id),
    )
    headers = _build_anthropic_headers(request, await reveal_field(anthropic_config, "api_key_enc") or "")

    try:
        async with httpx.AsyncClient(timeout=_ANTHROPIC_COUNT_TOKENS_TIMEOUT) as client:
            resp = await client.post(
                f"{ANTHROPIC_API_BASE}/v1/messages/count_tokens",
                headers=headers,
                content=body,
            )
    except httpx.TimeoutException as exc:
        raise HTTPException(status_code=504, detail="Anthropic API timeout") from exc
    except Exception as exc:
        logger.error("Anthropic API count_tokens error: %s", format_exception_message(exc), exc_info=True)
        raise HTTPException(status_code=502, detail="Anthropic API error. Please try again.") from exc

    return _anthropic_response(resp)
