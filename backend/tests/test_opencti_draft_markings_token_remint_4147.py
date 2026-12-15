"""#4147: the draft marking check keeps the token re-mint of the run's headers.

``check_opencti_draft_markings`` pinned its draft with a plain ``{**headers,
...}`` copy, which dropped ``RefreshableHeaders.refresh_fn``: ``_client`` then
opened a plain client, so neither the proactive re-mint (a token close to its
``exp``) nor the reactive one (OpenCTI's AUTH_REQUIRED) ran, and a
platform-managed JWT expired in the middle of the check. The run's auth guard
then refused every later OpenCTI call of the run.

Driven through the registered tool, the real ``_client`` / ``_graphql`` /
``AutoRefreshClient`` stack, with the inner ``httpx`` transport patched: no
socket is opened.
"""

from __future__ import annotations

import base64
import json
import re
import time
from pathlib import Path
from typing import Any
from unittest.mock import patch

import httpx
import pytest
from app.integrations.http import (JWT_PROACTIVE_REFRESH_SKEW_SECONDS,
                                   AutoRefreshClient, RefreshableHeaders)
from app.integrations.providers.opencti import knowledge
from app.integrations.providers.opencti._common import (
    _DRAFT_HEADER, _client, _describe_graphql_failure, _graphql, with_draft)
from app.services.integration_auth_guard import (AuthGuardedExecutor,
                                                 IntegrationAuthGuard)
from app.tools.base import CallableToolExecutor, ToolCall, ToolDefinition

BASE_URL = "https://cti.example.test"
AUTH_REQUIRED = {"errors": [{"message": "You must be logged in to do this.", "extensions": {"code": "AUTH_REQUIRED"}}]}
CLEAR = {"id": "m-clear", "standard_id": "", "definition": "TLP:CLEAR", "definition_type": "TLP", "x_opencti_order": 1}


def _jwt(seconds_from_now: float) -> str:
    def _seg(obj: dict[str, Any]) -> str:
        return base64.urlsafe_b64encode(json.dumps(obj).encode()).rstrip(b"=").decode()

    return f"{_seg({'alg': 'none'})}.{_seg({'exp': int(time.time() + seconds_from_now)})}.sig"


def _exp(auth: str | None) -> float:
    payload = (auth or "").removeprefix("Bearer ").split(".")[1]
    return float(json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))["exp"])


class _Remint:
    def __init__(self) -> None:
        self.calls = 0

    async def __call__(self) -> str:
        self.calls += 1
        # Valid past the stub's moved clock too (+1,000 s).
        return _jwt(3600)


class _Draft:
    """A stub OpenCTI: two pages of draft entities, a token refused once its ``exp`` passed."""

    def __init__(self, expire_after_first_page: bool) -> None:
        self.expire_after_first_page = expire_after_first_page
        self.sent: list[tuple[str, str | None, str | None]] = []
        self.clock_moved = False

    def _expired(self, auth: str | None) -> bool:
        now = time.time() + (1_000 if self.clock_moved else 0)
        return _exp(auth) <= now

    async def request(self, method: str, url: str, **kwargs: Any) -> httpx.Response:
        # Patched onto httpx.AsyncClient as this bound method: the client is not passed.
        headers = kwargs.get("headers") or {}
        body = kwargs.get("json") or {}
        query, variables = body.get("query", ""), body.get("variables") or {}
        auth = headers.get("Authorization")
        self.sent.append((auth or "", headers.get(_DRAFT_HEADER), variables.get("after")))
        req = httpx.Request(method.upper(), url)
        if self._expired(auth):
            return httpx.Response(200, json=AUTH_REQUIRED, request=req)
        if "DraftMarkingsEntities" in query:
            after = variables.get("after")
            if after is None:
                if self.expire_after_first_page:
                    # Page 2 is read once the build-time token has expired.
                    self.clock_moved = True
                page, info = [{"id": "e-1", "objectMarking": [CLEAR]}], {"hasNextPage": True, "endCursor": "1"}
            else:
                page, info = [{"id": "e-2", "objectMarking": [CLEAR]}], {"hasNextPage": False, "endCursor": "2"}
            data = {
                "draftWorkspaceEntities": {"pageInfo": {**info, "globalCount": 2}, "edges": [{"node": n} for n in page]}
            }
            return httpx.Response(200, json={"data": data}, request=req)
        if "DraftMarkingsRelationships" in query:
            data = {"draftWorkspaceRelationships": {"pageInfo": {"hasNextPage": False, "globalCount": 0}, "edges": []}}
            return httpx.Response(200, json={"data": data}, request=req)
        if "markingDefinitions(" in query:
            return httpx.Response(200, json={"data": {"markingDefinitions": {"edges": [{"node": CLEAR}]}}}, request=req)
        return httpx.Response(200, json={"data": {}}, request=req)


def _check(headers: RefreshableHeaders) -> Any:
    executor = CallableToolExecutor()
    knowledge.register_knowledge(BASE_URL, headers, executor, live_writes=True)
    return executor._handlers["check_opencti_draft_markings"]


@pytest.mark.asyncio
async def test_a_token_expiring_during_page_2_is_reminted_before_it_is_sent() -> None:
    """The proactive path: the copy carries the re-minter, so page 2 goes out on a fresh token."""
    remint = _Remint()
    # Inside the refresh skew: the first page already re-mints proactively.
    headers = RefreshableHeaders(
        {"Authorization": f"Bearer {_jwt(JWT_PROACTIVE_REFRESH_SKEW_SECONDS - 30)}"}, refresh_fn=remint
    )
    graph = _Draft(expire_after_first_page=False)
    with patch.object(httpx.AsyncClient, "request", graph.request):
        answer = await _check(headers)(draft_id="d-1")
    assert remint.calls == 1
    assert "Draft `d-1`: 2 object(s) checked" in answer
    assert "Partial check" not in answer and "unauthorized" not in answer
    assert all(draft == "d-1" for _auth, draft, _after in graph.sent if _after is not None)
    # The re-minted token reached the run's shared headers: the next tool uses it.
    assert headers["Authorization"] == graph.sent[-1][0]
    assert _DRAFT_HEADER not in headers, "the pinned draft never leaks into the shared headers"


@pytest.mark.asyncio
async def test_auth_required_on_page_2_reminted_and_the_page_replayed() -> None:
    """The reactive path: AUTH_REQUIRED on page 2 re-mints once and replays that page."""
    remint = _Remint()
    stale = f"Bearer {_jwt(300)}"
    headers = RefreshableHeaders({"Authorization": stale}, refresh_fn=remint)
    graph = _Draft(expire_after_first_page=True)
    with patch.object(httpx.AsyncClient, "request", graph.request):
        answer = await _check(headers)(draft_id="d-1")
    page_2 = [auth for auth, _draft, after in graph.sent if after == "1"]
    assert remint.calls == 1
    assert page_2[0] == stale and page_2[-1] != stale, "page 2 refused once, then replayed on the new token"
    assert headers["Authorization"] == page_2[-1]
    assert "Draft `d-1`: 2 object(s) checked" in answer
    assert "could not read" not in answer and "page not read" not in answer


@pytest.mark.asyncio
async def test_no_auth_failure_is_recorded_on_the_run_guard() -> None:
    """Through the run's auth guard: the check answers, so the next OpenCTI call is sent."""
    headers = RefreshableHeaders({"Authorization": f"Bearer {_jwt(300)}"}, refresh_fn=_Remint())
    inner = CallableToolExecutor()
    knowledge.register_knowledge(BASE_URL, headers, inner, live_writes=True)
    defs = [ToolDefinition(name="check_opencti_draft_markings", description="c", source="integration:opencti")]
    guard = IntegrationAuthGuard()
    executor = AuthGuardedExecutor(inner, defs, guard)
    graph = _Draft(expire_after_first_page=True)
    with patch.object(httpx.AsyncClient, "request", graph.request):
        first = await executor.execute_tool(
            ToolCall(id="1", name="check_opencti_draft_markings", arguments={"draft_id": "d-1"})
        )
        second = await executor.execute_tool(
            ToolCall(id="2", name="check_opencti_draft_markings", arguments={"draft_id": "d-1"})
        )
    assert "2 object(s) checked" in str(first.content)
    assert guard.failures() == [] and not guard.rejected("opencti")
    assert not second.refused and "2 object(s) checked" in str(second.content)


def test_the_pinned_copy_keeps_the_refreshable_client_and_lock() -> None:
    remint = _Remint()
    shared = RefreshableHeaders({"Authorization": "Bearer a", _DRAFT_HEADER: "run-draft"}, refresh_fn=remint)
    pinned = with_draft(shared, "d-1")
    assert isinstance(pinned, RefreshableHeaders)
    assert pinned.refresh_fn is remint and pinned.refresh_lock is shared.refresh_lock
    assert isinstance(_client(pinned), AutoRefreshClient)
    assert pinned[_DRAFT_HEADER] == "d-1" and shared[_DRAFT_HEADER] == "run-draft"
    pinned["Authorization"] = "Bearer b"
    assert shared["Authorization"] == "Bearer b"
    with pytest.raises(AttributeError):
        pinned.revoked_opencti_draft = "d-1"


def test_a_static_key_copy_stays_a_plain_client() -> None:
    pinned = with_draft({"Authorization": "Bearer static-key"}, "d-1")
    assert isinstance(_client(pinned), httpx.AsyncClient)


def test_a_platform_minted_token_is_never_worded_re_authorize() -> None:
    errors = AUTH_REQUIRED["errors"]
    managed = _describe_graphql_failure(
        errors, "Q", "draftWorkspaceEntities", "query Q { x }", auth_failure=True, managed=True
    )
    assert "re-authorize" not in managed and "the run can be retried" in managed
    static = _describe_graphql_failure(errors, "Q", "draftWorkspaceEntities", "query Q { x }", auth_failure=True)
    assert "re-authorize" in static


@pytest.mark.asyncio
async def test_a_refused_platform_token_says_retry_not_re_authorize() -> None:
    """Through ``_graphql``: a platform-minted JWT the platform could not re-mint is worded for a retry.

    (A fresh token refused again is the identity refusal of #3883, worded apart.)
    """

    async def _no_token() -> str:
        return ""

    headers = RefreshableHeaders({"Authorization": f"Bearer {_jwt(600)}"}, refresh_fn=_no_token)

    async def _refused(_client: httpx.AsyncClient, method: str, url: str, **kwargs: Any) -> httpx.Response:
        return httpx.Response(200, json=AUTH_REQUIRED, request=httpx.Request(method, url))

    with patch.object(httpx.AsyncClient, "request", _refused):
        async with _client(headers) as client:
            _data, err = await _graphql(client, BASE_URL, headers, "query Q { me { id } }")
    assert err is not None and "re-authorize" not in err and "the run can be retried" in err


def test_the_coverage_notice_of_a_refresh_failure_never_says_re_authorize() -> None:
    guard = IntegrationAuthGuard()
    guard.note_call("opencti")
    guard.record("opencti", "check_opencti_draft_markings", "Unauthorized: token rejected", after_refresh=True)
    notice = guard.coverage_notice()
    assert "Re-authorize" not in notice and "could not refresh" in notice
    static = IntegrationAuthGuard()
    static.note_call("jira")
    static.record("jira", "search_jira", "Unauthorized: token rejected")
    assert "Re-authorize" in static.coverage_notice()


def test_a_403_after_a_remint_keeps_the_re_authorize_wording() -> None:
    """A permission failure is not a refresh failure, even when the client re-minted first."""
    for tools in (["t1", "t2", "t3"], ["t1"]):
        guard = IntegrationAuthGuard()
        guard.note_call("opencti")
        if len(tools) == 1:
            guard.note_answer("opencti")
        for tool in tools:
            guard.record("opencti", tool, "Error: 403 Forbidden", after_refresh=True)
        assert "Re-authorize" in guard.coverage_notice()


def test_no_opencti_tool_copies_the_shared_headers_into_a_plain_dict() -> None:
    """Guard: a ``{**headers, ...}`` copy drops the re-minter; use ``with_draft`` (#4147)."""
    provider = Path(knowledge.__file__).parent
    offenders = []
    for path in sorted(provider.glob("*.py")):
        for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
            code = line.split("#", 1)[0]
            if re.search(r"\{\*\*(?:self\.)?_?headers\b", code) and "``" not in line:
                offenders.append(f"{path.name}:{lineno}: {line.strip()}")
    assert offenders == [], "pin a draft with _common.with_draft(headers, draft_id):\n" + "\n".join(offenders)
