# SPDX-License-Identifier: Apache-2.0

"""#6471: a rate limit sent as 403 (GitHub) reads as a rate limit and backs off; a permission refusal does not."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from app.integrations import http as http_mod
from app.integrations.http import format_http_error, is_rate_limited_response, safe_request
from app.integrations.providers.github.security import _advisory_write_error

SECONDARY = "You have exceeded a secondary rate limit. Please wait a few minutes before you try again."
REFUSED = "Resource not accessible by integration"
NOW = 1_000_000.0


def _resp(status: int, message: str = "", headers: dict[str, str] | None = None) -> httpx.Response:
    return httpx.Response(status, json={"message": message}, headers=headers)


@pytest.fixture(autouse=True)
def _clock(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("app.integrations.http.time.time", lambda: NOW)


async def _call(answers: list[httpx.Response], **kwargs: Any) -> tuple[Any, str | None, list[float], AsyncMock, int]:
    """One ``safe_request`` over *answers*: response, error, waits slept, dispatch note, answers left."""
    left = list(answers)
    client = httpx.AsyncClient(transport=httpx.MockTransport(lambda _request: left.pop(0)))
    sleep, note = AsyncMock(), AsyncMock()
    with (
        patch("app.integrations.http.asyncio.sleep", sleep),
        patch.object(http_mod, "_note_integration_rate_limit", note),
    ):
        async with client:
            resp, err = await safe_request(client, "get", "https://api.example.test/x", "GitHub", "read", **kwargs)
    return resp, err, [c.args[0] for c in sleep.await_args_list], note, len(left)


@pytest.mark.parametrize(
    ("resp", "advice"),
    [
        (_resp(403, SECONDARY), "Wait before trying again."),
        (_resp(403, "Slow down", {"Retry-After": "90"}), "Try again in 90 seconds."),
        (
            _resp(403, "Slow down", {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": str(int(NOW) + 600)}),
            "Try again in 600 seconds.",
        ),
        (_resp(403, "Slow down", {"X-RateLimit-Remaining": "0"}), "Wait before trying again."),
        (_resp(403, "Slow down", {"Retry-After": "nan"}), "Wait before trying again."),
    ],
)
def test_a_403_rate_limit_reads_as_a_rate_limit(resp: httpx.Response, advice: str) -> None:
    err = format_http_error(resp, "GitHub", "read x")
    assert is_rate_limited_response(resp)
    assert err.startswith(f"Error: GitHub rate limit exceeded while trying to read x. {advice} Detail: ")
    assert "permission" not in err and "scope" not in err


def test_a_permission_refusal_keeps_its_wording() -> None:
    # Every GitHub answer carries the quota headers: a quota left is no rate limit.
    resp = _resp(403, REFUSED, {"X-RateLimit-Remaining": "4999", "X-RateLimit-Reset": str(int(NOW) + 600)})
    assert format_http_error(resp, "GitHub", "read x") == (
        "Error: GitHub access denied while trying to read x — insufficient permissions or scopes. "
        f"The user should check the integration permissions. Detail: {REFUSED}"
    )


@pytest.mark.parametrize(
    ("headers", "advice"),
    [
        ({"Retry-After": "120"}, "Try again in 120 seconds."),
        ({}, "Wait a moment and try again."),
        ({"Retry-After": "Mon, 28 Dec 2026 09:00:00 GMT"}, "Wait a moment and try again."),
        ({"Retry-After": "nan"}, "Wait a moment and try again."),
        ({"Retry-After": "0"}, "Wait a moment and try again."),
        # Providers disagree on what this header holds: only Retry-After is read.
        ({"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": str(int(NOW) + 600)}, "Wait a moment and try again."),
    ],
)
def test_a_429_names_the_wait_its_retry_after_gives(headers: dict[str, str], advice: str) -> None:
    """#7036: the seconds to wait are said when the provider gives them."""
    assert format_http_error(_resp(429, "x", headers), "GitHub", "read x") == (
        f"Error: GitHub rate limit exceeded while trying to read x. {advice}"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "headers",
    [{"Retry-After": "5"}, {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": str(int(NOW) + 5)}],
)
async def test_a_short_wait_is_waited_out_then_the_200_is_returned(headers: dict[str, str]) -> None:
    resp, err, waits, note, _ = await _call([_resp(403, SECONDARY, headers), _resp(200)])
    assert err is None and resp.status_code == 200
    assert len(waits) == 1 and 5.0 <= waits[0] <= 6.0
    note.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("headers", [{"Retry-After": "31"}, {}])
async def test_a_long_or_unstated_wait_is_answered_at_once(headers: dict[str, str]) -> None:
    resp, err, waits, note, left = await _call([_resp(403, SECONDARY, headers), _resp(200)])
    assert resp is None and err is not None and "rate limit exceeded" in err
    assert ("Try again in 31 seconds." in err) is bool(headers)
    assert waits == [] and left == 1
    note.assert_awaited_once()


@pytest.mark.asyncio
async def test_the_retries_and_the_time_budget_stay_bounded() -> None:
    limited = {"Retry-After": "5"}
    retries = http_mod._RATE_LIMIT_MAX_RETRIES
    _, err, waits, _, left = await _call([_resp(403, SECONDARY, limited) for _ in range(retries + 2)])
    assert err is not None and len(waits) == retries and left == 1
    _, err, waits, _, _ = await _call([_resp(403, SECONDARY, limited)], max_total_seconds=2.0)
    assert err is not None and waits == []


@pytest.mark.asyncio
async def test_a_permission_refusal_is_not_retried() -> None:
    _, err, waits, note, left = await _call([_resp(403, REFUSED), _resp(200)])
    assert err is not None and "insufficient permissions" in err
    assert waits == [] and left == 1
    note.assert_not_awaited()


@pytest.mark.asyncio
async def test_an_expected_403_is_silent_but_a_rate_limit_is_logged() -> None:
    with patch.object(http_mod, "_log_request_warning") as warn:
        resp, _, _, _, _ = await _call([_resp(403, REFUSED)], expected_statuses={403})
        assert resp.status_code == 403
        warn.assert_not_called()
        await _call([_resp(403, SECONDARY)], expected_statuses={403})
        warn.assert_called_once()


def test_a_rate_limited_advisory_write_names_no_permission() -> None:
    err = format_http_error(_resp(403, SECONDARY), "GitHub", "create a security advisory in acme/api")
    assert _advisory_write_error("acme/api", err, 403) == err
    refused = format_http_error(_resp(403, REFUSED), "GitHub", "create a security advisory in acme/api")
    assert "advisory write permission" in _advisory_write_error("acme/api", refused, 403)
