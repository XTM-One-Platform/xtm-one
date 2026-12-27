# SPDX-License-Identifier: Apache-2.0
"""Refused (403) or rejected (401): read from the status, never from a vendor's words (#6761).

The run's auth guard stops calling an integration on a rejected credential and
keeps the others of its tools on a refused call, so taking one for the other
either blinds a run or lets it hammer a dead credential.
"""

from __future__ import annotations

from typing import Any

import httpx
import pytest

from app.integrations.http import format_http_error, graphql_denied_status, is_access_denied_error
from app.integrations.providers.github import _common as github
from app.integrations.providers.opencti._common import _describe_graphql_failure, _operation_names
from app.services import autonomous_pentest as ap
from app.services.integration_auth_guard import AuthGuardedExecutor, IntegrationAuthGuard, auth_failure_status
from app.tools.base import ToolCall, ToolDefinition, ToolResult, is_auth_failure_result

_UNSEEN = {
    "message": "Validation Failed",
    "errors": [
        {
            "message": "The listed users and repositories cannot be searched either because the resources "
            "do not exist or you do not have permission to view them."
        }
    ],
}
_READ = "query ReadThing { reports { id } }"


def _answer(status: int, body: Any, provider: str = "Acme", action: str = "list things") -> str:
    response = httpx.Response(status, json=body, request=httpx.Request("GET", "https://api.example.test/x"))
    return format_http_error(response, provider, action)


@pytest.mark.parametrize("provider", ["Jira", "HubSpot", "Acme"])
@pytest.mark.parametrize("said", ["Forbidden", "Accès refusé", "アクセスが拒否されました", ""])
def test_a_403_is_a_refusal_whatever_the_provider_says(provider: str, said: str) -> None:
    text = _answer(403, {"message": said}, provider)
    assert is_auth_failure_result(text)
    assert auth_failure_status(text) == "403"


@pytest.mark.parametrize("said", ["Unauthorized", "Forbidden: jeton expiré", "無効なトークン"])
def test_a_401_is_a_rejected_credential_whatever_the_provider_says(said: str) -> None:
    text = _answer(401, {"message": said})
    assert is_auth_failure_result(text)
    assert auth_failure_status(text) == "401"


@pytest.mark.parametrize(
    ("text", "status"),
    [
        ("Error: 403 Forbidden - permission denied", "403"),
        ("Client error '403 Forbidden' for url 'https://api.example.test/x'", "403"),
        ("Error: 401 Unauthorized - token rejected", "401"),
        # The words alone name no status: the credential itself was rejected.
        ("Error: Acme authentication failed: this token is forbidden", "401"),
        ("", "401"),
    ],
)
def test_the_status_is_the_one_the_failure_states(text: str, status: str) -> None:
    assert auth_failure_status(text) == status


def test_opencti_says_a_missing_capability_is_a_403_and_a_dead_token_is_not() -> None:
    refused = _describe_graphql_failure(
        [{"message": "Vous n'êtes pas autorisé.", "extensions": {"code": "FORBIDDEN_ACCESS"}}],
        *_operation_names(_READ),
        _READ,
    )
    dead = _describe_graphql_failure(
        [{"message": "You must be logged in to do this."}], *_operation_names(_READ), _READ
    )
    assert is_auth_failure_result(refused) and auth_failure_status(refused) == "403"
    assert is_auth_failure_result(dead) and auth_failure_status(dead) == "401"


@pytest.mark.parametrize(
    ("errors", "expected"),
    [
        ([{"type": "FORBIDDEN", "message": "x"}], " (403)"),
        ([{"type": "NOT_FOUND"}, {"type": "INSUFFICIENT_SCOPES"}], " (403)"),
        ([{"message": "x", "extensions": {"code": "FORBIDDEN"}}], " (403)"),
        ([{"message": "this is FORBIDDEN"}], ""),
        ([{"type": "NOT_FOUND"}, "text"], ""),
        (None, ""),
        ("FORBIDDEN", ""),
    ],
)
def test_a_graphql_refusal_is_read_from_its_code(errors: Any, expected: str) -> None:
    assert graphql_denied_status(errors) == expected


async def _github_request(monkeypatch: pytest.MonkeyPatch, status: int, body: Any) -> str:
    async def answer(*_args: Any, **_kwargs: Any) -> tuple[None, str]:
        return None, _answer(status, body, "GitHub", "search issues")

    monkeypatch.setattr(github, "_http_safe_request", answer)
    _, err = await github.safe_request(None, "get", "https://api.github.com/search/issues", "GitHub", "search issues")
    assert err is not None
    return err


async def test_github_words_a_search_it_refuses_as_a_403(monkeypatch: pytest.MonkeyPatch) -> None:
    err = await _github_request(monkeypatch, 422, _UNSEEN)
    assert err.startswith("Error: GitHub access denied while trying to search issues")
    assert "cannot be searched" in err
    assert is_auth_failure_result(err) and is_access_denied_error(err)


async def test_github_keeps_a_wrong_argument_a_wrong_argument(monkeypatch: pytest.MonkeyPatch) -> None:
    err = await _github_request(
        monkeypatch, 422, {"message": "Validation Failed", "errors": [{"message": "q is empty"}]}
    )
    assert "validation error" in err and "q is empty" in err
    assert not is_auth_failure_result(err)


class _Inner:
    def __init__(self, answers: list[str]) -> None:
        self.answers = answers

    async def execute_tool(self, call: ToolCall) -> ToolResult:
        return ToolResult(tool_call_id=call.id, content=self.answers.pop(0))


async def test_one_unseen_repository_does_not_stop_github_for_the_run(monkeypatch: pytest.MonkeyPatch) -> None:
    """The 422 used to be recorded as a rejected credential: every later GitHub call was refused."""
    refused = await _github_request(monkeypatch, 422, _UNSEEN)
    names = ("search_github_issues", "get_github_pr")
    guard = IntegrationAuthGuard()
    executor = AuthGuardedExecutor(
        _Inner([refused, "PR #1"]),
        [ToolDefinition(name=name, description=name, source="integration:github") for name in names],
        guard,
    )
    await executor.execute_tool(ToolCall(id="1", name=names[0], arguments={}))
    second = await executor.execute_tool(ToolCall(id="2", name=names[1], arguments={}))
    assert second.content == "PR #1" and not second.refused
    assert guard.failures_of("github") == "403"
    assert guard.coverage()["partial"] == ["github"]


def _message(content: str, *, is_error: bool = False) -> dict[str, Any]:
    return {"role": "tool", "name": "author_openaev_attack_path_step", "content": content, "is_error": is_error}


def test_progress_reads_the_flag_whatever_the_language() -> None:
    assert not ap.cycle_made_progress([_message("L'étape n'a pas pu être créée.", is_error=True)])
    assert ap.cycle_made_progress([_message("L'étape a été créée.")])


@pytest.mark.parametrize(
    "authored",
    [
        "Authored attack-path step s1: Detect unauthorized access to the vault.",
        "Authored attack-path step s2: Trigger a rate limit on the login page.",
        "Failed-login burst: step s3 authored.",
    ],
)
def test_a_step_about_a_refusal_is_progress(authored: str) -> None:
    """Such a step counted as a failure, so a working cycle fed the stall guard."""
    assert ap.cycle_made_progress([_message(authored)])
    assert not ap.cycle_auth_failed([_message(authored)] * 3)
