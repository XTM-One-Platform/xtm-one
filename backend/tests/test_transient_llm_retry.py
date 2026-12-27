"""Automatic retry of transient LLM provider failures.

A run that failed because the model provider was unhealthy (rate limit /
quota, overload, outage, connection failure) is retried automatically — no
``retry_on_failure`` opt-in — a bounded number of times with an exponential,
jittered delay so the retry never lands in the same rate-limit window.
"""

from __future__ import annotations

from collections.abc import Callable

import httpx
import pytest

from app.core.config import settings
from app.llm.base import ContextOverflowError, ModelDeclinedError
from app.llm.router import AllProvidersFailedError
from app.services.assignment_engine import _transient_retry_delay_seconds
from app.services.failure_causes import PipelineToolFailedError, is_passing_provider_failure
from app.services.quota import QuotaExceededError
from tests import provider_sdk_errors as sdk

# ---------------------------------------------------------------------------
# Which failures pass, read from the exception the run died on
# ---------------------------------------------------------------------------

_RATE_LIMITED = sdk.openai_error(429, "Trop de demandes", code="rate_limit_exceeded")
_REFUSED = sdk.openai_error(400, "Unsupported value", type="invalid_request_error")
_DECLINED = ModelDeclinedError(model="m", category="cyber")

PASSING: dict[str, Callable[[], BaseException]] = {
    "anthropic 429": lambda: sdk.anthropic_error(429, "rate_limit_error", "Slow down"),
    "anthropic 529": lambda: sdk.anthropic_error(529, "overloaded_error", "Overloaded"),
    "anthropic 500": lambda: sdk.anthropic_error(500, "api_error", "Internal server error"),
    "anthropic overloaded mid-stream": lambda: sdk.anthropic_stream_error("overloaded_error", "Overloaded"),
    "anthropic unreachable": sdk.anthropic_unreachable,
    "openai 429 in French": lambda: _RATE_LIMITED,
    "openai out of quota": lambda: sdk.openai_error(429, "You exceeded your quota", code="insufficient_quota"),
    "openai unreachable": sdk.openai_unreachable,
    "openai server error mid-stream": lambda: sdk.openai_stream_error("Sorry", code="server_error"),
    "a proxy's 502 page": lambda: sdk.openai_page_error(502, "<html>502 Bad Gateway</html>"),
    "gateway relaying a 429": lambda: sdk.gateway_upstream_error("429 Too Many Requests", retryable=True),
    "gemini 429": lambda: sdk.gemini_error(429, "RESOURCE_EXHAUSTED", "Quota exceeded for quota metric"),
    "gemini 503": lambda: sdk.gemini_error(503, "UNAVAILABLE", "This model is busy."),
    "bedrock 429": lambda: sdk.bedrock_error(429, "ThrottlingException", "Rate exceeded"),
    "bedrock throttled mid-stream": lambda: sdk.bedrock_stream_error("throttlingException", "Too many requests"),
    "a stream cut by the network": lambda: httpx.RemoteProtocolError("peer closed connection"),
    "a chain whose first model was rate-limited": lambda: AllProvidersFailedError(
        [("first", _RATE_LIMITED), ("last", _REFUSED)]
    ),
    "a chain that ended on a decline after a rate limit": lambda: AllProvidersFailedError(
        [("first", _RATE_LIMITED), ("last", _DECLINED)]
    ),
}

LASTING: dict[str, Callable[[], BaseException]] = {
    "openai 401": lambda: sdk.openai_error(401, "Incorrect API key", code="invalid_api_key"),
    "openai 400": lambda: _REFUSED,
    "openai 413": lambda: sdk.openai_error(413, "too big"),
    "anthropic dry account": lambda: sdk.anthropic_error(
        400, "invalid_request_error", "Your credit balance is too low to access the Anthropic API."
    ),
    "gateway relaying a 400": lambda: sdk.gateway_upstream_error("400 Bad Request", retryable=False),
    "gateway relaying a 401": lambda: sdk.gateway_upstream_error("401 Unauthorized", retryable=False),
    "openai timeout": lambda: sdk.openai_unreachable(httpx.ReadTimeout),
    "a declined turn": lambda: _DECLINED,
    "a conversation too long": lambda: ContextOverflowError(
        estimated_tokens=12_429, context_window=8_192, model="gpt-4"
    ),
    "the platform's own quota": lambda: QuotaExceededError("agentic", limit=100, current=100, period="month"),
    "a chain whose models all refused": lambda: AllProvidersFailedError([("first", _REFUSED), ("last", _REFUSED)]),
    # The chain says so itself: asking the same models again gets the same decline.
    "a chain declined before its last model failed": lambda: AllProvidersFailedError(
        [("first", _DECLINED), ("last", _RATE_LIMITED)]
    ),
    "a chain stopped by the size of the request": lambda: AllProvidersFailedError(
        [("first", _RATE_LIMITED), ("last", sdk.openai_error(413, "too big"))]
    ),
    # What is no provider's failure, whatever its words.
    "a pipeline tool that names a 503": lambda: PipelineToolFailedError(
        "GitHub answered 503 Service Unavailable", error_code="prepare"
    ),
    "a bug that names a rate limit": lambda: KeyError("rate limit"),
    "a token count": lambda: ValueError("the context window is 429,000 tokens"),
}


@pytest.mark.parametrize("make", PASSING.values(), ids=PASSING.keys())
def test_a_failure_of_the_provider_that_passes_is_retried(make: Callable[[], BaseException]) -> None:
    assert is_passing_provider_failure(make()) is True


@pytest.mark.parametrize("make", LASTING.values(), ids=LASTING.keys())
def test_a_failure_that_lasts_is_not(make: Callable[[], BaseException]) -> None:
    assert is_passing_provider_failure(make()) is False


# ---------------------------------------------------------------------------
# Backoff + jitter
# ---------------------------------------------------------------------------


def test_delay_is_exponential_and_capped(monkeypatch):
    monkeypatch.setattr(settings, "assignment_transient_retry_base_seconds", 100)
    monkeypatch.setattr(settings, "assignment_transient_retry_max_delay_seconds", 300)
    # Freeze the jitter at the top of the range to check the raw slots.
    monkeypatch.setattr("app.services.assignment_engine.random.uniform", lambda a, b: b)
    assert _transient_retry_delay_seconds(0) == 100  # base * 2^0
    assert _transient_retry_delay_seconds(1) == 200  # base * 2^1
    assert _transient_retry_delay_seconds(2) == 300  # capped
    assert _transient_retry_delay_seconds(10) == 300  # still capped


def test_delay_jitter_stays_within_half_to_full_slot(monkeypatch):
    monkeypatch.setattr(settings, "assignment_transient_retry_base_seconds", 120)
    monkeypatch.setattr(settings, "assignment_transient_retry_max_delay_seconds", 900)
    for _ in range(200):
        delay = _transient_retry_delay_seconds(0)
        assert 60 <= delay <= 120
        delay = _transient_retry_delay_seconds(1)
        assert 120 <= delay <= 240


def test_delay_never_below_one_second(monkeypatch):
    monkeypatch.setattr(settings, "assignment_transient_retry_base_seconds", 1)
    monkeypatch.setattr(settings, "assignment_transient_retry_max_delay_seconds", 1)
    monkeypatch.setattr("app.services.assignment_engine.random.uniform", lambda a, b: a)
    assert _transient_retry_delay_seconds(0) >= 1
