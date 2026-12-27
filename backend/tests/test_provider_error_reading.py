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

"""What a provider's error says, read from its type, status and code (#6761).

Two answers decide for the whole platform: whether a request was over the size
a provider takes (the failover stops, the user is told to start a new
conversation), and whether no model could be called at all (the action is given
back free). Every error here is the one the provider's own SDK raises.
"""

from __future__ import annotations

from collections.abc import Callable

import httpx
import pytest

from app.llm.openai_responses import ResponsesStreamError
from app.llm.provider_access import NoProviderToCallError, NoUsableProviderError, ProviderNotUsableError
from app.llm.router import (
    AllProvidersFailedError,
    FailoverLLMProvider,
    is_provider_unavailable_error,
    is_request_too_large_error,
)
from tests import provider_sdk_errors as sdk


def _botocore(name: str, **fields: object) -> Exception:
    from botocore import exceptions  # type: ignore[import-untyped]

    error: Exception = getattr(exceptions, name)(endpoint_url="https://bedrock.example", **fields)
    return error


#: No model answered: the action is given back free.
OUTAGES = {
    "anthropic 529": lambda: sdk.anthropic_error(529, "overloaded_error", "Overloaded"),
    "anthropic 503": lambda: sdk.anthropic_error(503, "api_error", "Service Unavailable"),
    "anthropic overloaded mid-stream": lambda: sdk.anthropic_stream_error("overloaded_error", "Overloaded"),
    "anthropic unreachable": sdk.anthropic_unreachable,
    "anthropic timeout": lambda: sdk.anthropic_unreachable(httpx.ReadTimeout),
    "openai 502 page": lambda: sdk.openai_page_error(502, "<html>502 Bad Gateway</html>"),
    "openai 503": lambda: sdk.openai_error(503, "The engine is currently overloaded", type="server_error"),
    "openai 503 in Japanese": lambda: sdk.openai_error(503, "現在ご利用いただけません"),
    "openai 504": lambda: sdk.openai_error(504, "upstream request timeout"),
    "openai overloaded mid-stream": lambda: sdk.openai_stream_error(
        "Our servers are currently overloaded.", code="server_is_overloaded"
    ),
    "openrouter 502 mid-stream": lambda: sdk.openai_stream_error("Provider returned error", code=502),
    "litellm 503 mid-stream": lambda: sdk.openai_stream_error("litellm.ServiceUnavailableError: down", code="503"),
    "openai unreachable": sdk.openai_unreachable,
    "openai timeout": lambda: sdk.openai_unreachable(httpx.ReadTimeout),
    "responses stream overloaded": lambda: ResponsesStreamError(
        "gpt-6", "server_is_overloaded", "Our servers are currently overloaded."
    ),
    "gateway shedding load": lambda: sdk.openai_error(503, "the gateway is overloaded", code="gateway_overloaded"),
    "gateway open circuit": lambda: sdk.openai_error(502, "the circuit is open", code="provider_error", retryable=True),
    "gemini 503": lambda: sdk.gemini_error(503, "UNAVAILABLE", "The model is overloaded. Please try again later."),
    "gemini 503 in other words": lambda: sdk.gemini_error(503, "UNAVAILABLE", "This model is busy."),
    "gemini 504": lambda: sdk.gemini_error(504, "DEADLINE_EXCEEDED", "Deadline expired before completion."),
    "bedrock 503": lambda: sdk.bedrock_error(503, "ServiceUnavailableException", "Try again."),
    "bedrock mid-stream": lambda: sdk.bedrock_stream_error("serviceUnavailableException", "Try again."),
    "bedrock model timeout": lambda: sdk.bedrock_error(408, "ModelTimeoutException", "The model timed out."),
    "bedrock unreachable": lambda: _botocore("EndpointConnectionError"),
    "bedrock read timeout": lambda: _botocore("ReadTimeoutError"),
    "bedrock connection closed": lambda: _botocore("ConnectionClosedError"),
    "a stream cut by the network": lambda: httpx.RemoteProtocolError("peer closed connection"),
    "a refused connection": lambda: httpx.ConnectError("All connection attempts failed"),
    "a bare timeout": TimeoutError,
    "a bare connection error": ConnectionError,
    "no provider configured": lambda: NoProviderToCallError("Aucun fournisseur configuré."),
    "no provider for this caller": lambda: NoUsableProviderError("None for you."),
}

#: A provider that answered, or nothing about a provider: never free.
NOT_OUTAGES = {
    "anthropic 429": lambda: sdk.anthropic_error(429, "rate_limit_error", "Too many tokens per minute"),
    "anthropic 429 mid-stream": lambda: sdk.anthropic_stream_error("rate_limit_error", "Too many tokens"),
    "anthropic 500": lambda: sdk.anthropic_error(500, "api_error", "Internal server error"),
    "anthropic 401": lambda: sdk.anthropic_error(401, "authentication_error", "invalid x-api-key"),
    "anthropic dry account": lambda: sdk.anthropic_error(
        400, "invalid_request_error", "Your credit balance is too low to access the Anthropic API."
    ),
    "openai 429": lambda: sdk.openai_error(429, "Rate limit reached", code="rate_limit_exceeded"),
    "openai 429 in French": lambda: sdk.openai_error(429, "Trop de demandes"),
    "openai dry account": lambda: sdk.openai_error(429, "You exceeded your quota", code="insufficient_quota"),
    "a proxy's 503 for a dry account": lambda: sdk.openai_error(503, "upstream refused", code="insufficient_quota"),
    "a proxy's 503 for a rate limit": lambda: sdk.openai_error(503, "slow down", code="rate_limit_exceeded"),
    "openai 402": lambda: sdk.openai_error(402, "Insufficient credits"),
    "openai 403": lambda: sdk.openai_error(403, "This key may not use the model"),
    "openai 500": lambda: sdk.openai_error(500, "The server had an error", type="server_error"),
    "openai 429 mid-stream": lambda: sdk.openai_stream_error("Rate limit", code="rate_limit_exceeded"),
    "responses stream rate limit": lambda: ResponsesStreamError("gpt-6", "rate_limit_exceeded", "Rate limit reached"),
    "gateway relaying a 429": lambda: sdk.gateway_upstream_error("429 Too Many Requests", retryable=True),
    "gateway relaying a 401": lambda: sdk.gateway_upstream_error("401 Unauthorized", retryable=False),
    "gateway relaying a 400": lambda: sdk.gateway_upstream_error("400 Bad Request", retryable=False),
    "gemini 429": lambda: sdk.gemini_error(429, "RESOURCE_EXHAUSTED", "Quota exceeded"),
    "gemini 403": lambda: sdk.gemini_error(403, "PERMISSION_DENIED", "No access"),
    "bedrock 429": lambda: sdk.bedrock_error(429, "ThrottlingException", "Too many requests"),
    "bedrock throttled mid-stream": lambda: sdk.bedrock_stream_error("throttlingException", "Too many requests"),
    "AI switched off for the caller": lambda: ProviderNotUsableError("AI is switched off for your group."),
    "a tool crash naming a timeout": lambda: RuntimeError("the export timed out: request timed out"),
    "a tool that is not configured": lambda: RuntimeError("SMTP is not configured"),
    "a bug": lambda: KeyError("tool_result"),
}

#: A request over the size a provider takes.
TOO_LARGE = {
    "anthropic 413": lambda: sdk.anthropic_error(413, "request_too_large", "Request exceeds the maximum size"),
    "anthropic PDF page cap": lambda: sdk.anthropic_error(
        400, "invalid_request_error", "messages.0.content.1: A maximum of 600 PDF pages may be provided."
    ),
    "openai 413": lambda: sdk.openai_error(413, "Maximum content size limit (26214400) exceeded", type="server_error"),
    "openai 413 in Spanish": lambda: sdk.openai_error(413, "La solicitud es demasiado grande"),
    "nginx 413 page": lambda: sdk.openai_page_error(413, "<html>413 Request Entity Too Large (nginx)</html>"),
    "litellm 413": lambda: sdk.openai_error(413, "too big", code="413"),
    "a proxy relaying Anthropic's 413": lambda: sdk.openai_error(
        500, 'AnthropicException - {"type":"error","error":{"type":"request_too_large"}}'
    ),
    "gateway relaying the PDF page cap": lambda: sdk.gateway_upstream_error(
        "400 Bad Request: A maximum of 600 PDF pages may be provided.", retryable=False
    ),
    "gemini 400": lambda: sdk.gemini_error(
        400, "INVALID_ARGUMENT", "Request payload size exceeds the limit: 20971520 bytes."
    ),
}


@pytest.mark.parametrize("make", OUTAGES.values(), ids=OUTAGES.keys())
def test_no_model_answered(make: Callable[[], Exception]) -> None:
    exc = make()
    assert is_provider_unavailable_error(exc) is True
    assert is_provider_unavailable_error(AllProvidersFailedError([("first", KeyError()), ("last", exc)])) is True
    assert is_request_too_large_error(exc) is False


@pytest.mark.parametrize("make", NOT_OUTAGES.values(), ids=NOT_OUTAGES.keys())
def test_an_answer_or_a_failure_of_our_own_is_no_outage(make: Callable[[], Exception]) -> None:
    exc = make()
    assert is_provider_unavailable_error(exc) is False
    assert is_request_too_large_error(exc) is False


@pytest.mark.parametrize("make", TOO_LARGE.values(), ids=TOO_LARGE.keys())
def test_a_request_over_the_size_stops_the_failover(make: Callable[[], Exception]) -> None:
    from app.api.v1.chat import _friendly_error_message

    exc = make()
    told = _friendly_error_message(exc).lower()
    assert "too large" in told and "new conversation" in told
    assert is_request_too_large_error(exc) is True
    assert FailoverLLMProvider._is_non_failoverable(exc) is True
    assert is_provider_unavailable_error(exc) is False


def test_a_rate_limit_answered_as_a_413_is_no_size_error() -> None:
    """Groq answers its tokens-per-minute limit with a 413: another provider may take the request."""
    exc = sdk.openai_error(413, "Request too large on tokens per minute (TPM)", code="rate_limit_exceeded")
    assert is_request_too_large_error(exc) is False
    assert FailoverLLMProvider._is_non_failoverable(exc) is False
    assert is_provider_unavailable_error(exc) is False


def test_a_size_wording_counts_on_a_refused_request_only() -> None:
    """The words a provider declares are read on its 400, never in the text of any other error."""
    quoted = "the document says: request payload size exceeds the limit"
    assert is_request_too_large_error(RuntimeError(quoted)) is False
    assert is_request_too_large_error(sdk.openai_error(500, quoted)) is False
