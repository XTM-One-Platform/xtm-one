"""A 401 with no re-mint attempted on a platform-managed integration (#4165).

The run's auth guard re-mints the token once and sends the call again before it
refuses the integration for the rest of the run:

* the retry answers: no auth failure is recorded and the next call of the same
  integration is sent;
* the re-mint fails or the retry answers 401 again: the integration is refused
  with the "could not be refreshed" wording;
* a static credential (no re-mint) keeps one 401 refusing later calls with the
  "re-authorize" wording;
* a 403 is never retried.
"""

from __future__ import annotations

import time
from collections.abc import Awaitable, Callable

import pytest
from app.integrations.http import RefreshableHeaders, ensure_fresh_token
from app.services.integration_auth_guard import (AuthGuardedExecutor,
                                                 IntegrationAuthGuard)
from app.tools.base import ToolCall, ToolDefinition, ToolResult

INTEGRATION_ID = "11111111-1111-1111-1111-111111111111"
UNAUTHORIZED = "Error: 401 Unauthorized - token rejected"
FORBIDDEN = "Error: 403 Forbidden - permission denied"


def _jwt(seconds_left: float) -> str:
    """An unsigned JWT whose ``exp`` is *seconds_left* from now (timing only)."""
    import base64
    import json

    def _b64(data: dict) -> str:
        return base64.urlsafe_b64encode(json.dumps(data).encode()).decode().rstrip("=")

    return f"{_b64({'alg': 'none'})}.{_b64({'exp': int(time.time() + seconds_left)})}.sig"


class _Provider:
    """A provider's executor: each call refreshes proactively, then sends the token.

    *accepted* decides whether the peer accepts the token a call sends.
    """

    def __init__(
        self,
        accepted: Callable[[str], bool],
        remint: Callable[[], Awaitable[str | None]],
        *,
        remintable: bool = True,
        answer_on_reject: str = UNAUTHORIZED,
    ) -> None:
        # A token the proactive refresh leaves alone: nine minutes left (a
        # re-minted one has ten, so the two never compare equal).
        self.headers = RefreshableHeaders({"Authorization": f"Bearer {_jwt(540)}"}, refresh_fn=remint)
        self.accepted = accepted
        self.answer_on_reject = answer_on_reject
        self.sent: list[tuple[str, str]] = []
        self.remintable: set[str] = {INTEGRATION_ID} if remintable else set()

    async def execute_tool(self, call: ToolCall) -> ToolResult:
        refresh_fn = self.headers.refresh_fn
        assert refresh_fn is not None
        await ensure_fresh_token(self.headers, refresh_fn)
        token = self.headers["Authorization"]
        self.sent.append((call.name, token))
        content = "ok" if self.accepted(token) else self.answer_on_reject
        return ToolResult(tool_call_id=call.id, content=content)


def _defs() -> list[ToolDefinition]:
    return [
        ToolDefinition(name=name, description=name, source="integration:opencti", entity_id=INTEGRATION_ID)
        for name in ("list_opencti_reports", "list_opencti_indicators")
    ]


def _call(n: int, name: str = "list_opencti_reports") -> ToolCall:
    return ToolCall(id=str(n), name=name, arguments={})


@pytest.mark.asyncio
async def test_a_401_with_no_remint_remints_once_retries_and_keeps_the_integration() -> None:
    fresh = _jwt(600)
    mints: list[str] = []

    async def _remint() -> str:
        mints.append(fresh)
        return fresh

    provider = _Provider(lambda token: token == f"Bearer {fresh}", _remint)
    guard = IntegrationAuthGuard()
    executor = AuthGuardedExecutor(provider, _defs(), guard)

    first = await executor.execute_tool(_call(1))
    second = await executor.execute_tool(_call(2, "list_opencti_indicators"))

    assert first.content == "ok" and not first.is_error
    assert second.content == "ok" and not second.refused
    # One re-mint, the failing call sent twice, the next call sent once.
    assert len(mints) == 1
    assert [name for name, _ in provider.sent] == [
        "list_opencti_reports",
        "list_opencti_reports",
        "list_opencti_indicators",
    ]
    assert guard.failures() == []
    assert guard.coverage()["readable"] == ["opencti"]
    assert not guard.rejected("opencti")


@pytest.mark.asyncio
async def test_a_401_after_the_remint_refuses_with_the_could_not_be_refreshed_wording() -> None:
    async def _remint() -> str:
        return _jwt(600)

    provider = _Provider(lambda _token: False, _remint)
    guard = IntegrationAuthGuard()
    executor = AuthGuardedExecutor(provider, _defs(), guard)

    first = await executor.execute_tool(_call(1))
    refused = await executor.execute_tool(_call(2, "list_opencti_indicators"))

    assert first.content == UNAUTHORIZED
    assert len(provider.sent) == 2  # the call and its single retry, nothing after
    assert refused.refused and "could not be refreshed" in refused.content
    assert "re-authorized" not in refused.content
    assert guard.refresh_failed("opencti")
    assert [(f["integration"], f["status"]) for f in guard.failures()] == [("opencti", "401")]


@pytest.mark.asyncio
async def test_a_remint_that_raises_refuses_with_the_could_not_be_refreshed_wording() -> None:
    async def _remint() -> str:
        raise RuntimeError("mint refused")

    provider = _Provider(lambda _token: False, _remint)
    guard = IntegrationAuthGuard()
    executor = AuthGuardedExecutor(provider, _defs(), guard)

    await executor.execute_tool(_call(1))
    refused = await executor.execute_tool(_call(2, "list_opencti_indicators"))

    assert len(provider.sent) == 2
    assert refused.refused and "could not be refreshed" in refused.content


@pytest.mark.asyncio
async def test_a_static_credential_401_still_refuses_with_the_reauthorize_wording() -> None:
    mints: list[int] = []

    async def _remint() -> str:
        mints.append(1)
        return _jwt(600)

    provider = _Provider(lambda _token: False, _remint, remintable=False)
    guard = IntegrationAuthGuard()
    executor = AuthGuardedExecutor(provider, _defs(), guard)

    await executor.execute_tool(_call(1))
    refused = await executor.execute_tool(_call(2, "list_opencti_indicators"))

    assert mints == [] and len(provider.sent) == 1
    assert refused.refused and "until it is re-authorized" in refused.content
    assert not guard.refresh_failed("opencti")


@pytest.mark.asyncio
async def test_a_403_is_never_retried() -> None:
    mints: list[int] = []

    async def _remint() -> str:
        mints.append(1)
        return _jwt(600)

    provider = _Provider(lambda _token: False, _remint, answer_on_reject=FORBIDDEN)
    guard = IntegrationAuthGuard()
    executor = AuthGuardedExecutor(provider, _defs(), guard)

    result = await executor.execute_tool(_call(1))
    after = await executor.execute_tool(_call(2, "list_opencti_indicators"))

    assert result.content == FORBIDDEN
    assert mints == [] and len(provider.sent) == 2  # one call each, no retry
    assert not after.refused
    assert guard.failures_of("opencti") == "403"


@pytest.mark.asyncio
async def test_outside_the_guard_retry_a_token_far_from_expiry_is_not_reminted() -> None:
    """The forced re-mint exists only inside the guard's retry."""
    mints: list[int] = []

    async def _remint() -> str:
        mints.append(1)
        return _jwt(600)

    headers = RefreshableHeaders({"Authorization": f"Bearer {_jwt(600)}"}, refresh_fn=_remint)
    await ensure_fresh_token(headers, _remint)
    assert mints == []
