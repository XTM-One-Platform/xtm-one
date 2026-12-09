"""Inline review comments of a whole repository, from a date.

A fake ``safe_request`` answers the listing. The tests check the request, the
line with its PR number and date, the continuation and the empty answer.
"""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

from app.integrations.providers.github import build_tools

_SAFE_REQUEST = "app.integrations.providers.github._common.safe_request"


def _comment(number: int, login: str, body: str, path: str = "a/B.java", line: int = 7) -> dict:
    return {
        "user": {"login": login},
        "path": path,
        "line": line,
        "body": body,
        "created_at": "2026-12-03T09:30:00Z",
        "pull_request_url": f"https://api.github.com/repos/o/r/pulls/{number}",
    }


class FakeRequest:
    def __init__(self, comments: list[dict]) -> None:
        self.comments = comments
        self.calls: list[dict] = []

    async def __call__(self, client, method, url, provider, action, **kwargs):
        self.calls.append({"url": url, **kwargs})
        response = MagicMock()
        response.json.return_value = self.comments
        return response, None


def _tools():
    executor = MagicMock()
    executor.register = MagicMock()
    definitions = build_tools("fake-token", executor)
    handlers = {call[0][0]: call[0][1] for call in executor.register.call_args_list}
    return handlers, {d.name: d for d in definitions}


@pytest.mark.asyncio
async def test_a_comment_line_names_its_pull_request_date_and_author():
    handlers, _ = _tools()
    fake = FakeRequest([_comment(9446, "alice", "Could we drop\nthis export?")])
    with patch(_SAFE_REQUEST, new=fake):
        answer = await handlers["list_github_repo_review_comments"]("o/r", "2026-12-01")
    assert "PR #9446 2026-12-03 [alice] a/B.java:7 — Could we drop this export?" in answer
    assert fake.calls[0]["url"].endswith("/repos/o/r/pulls/comments")
    assert fake.calls[0]["params"] == {
        "since": "2026-12-01",
        "sort": "created",
        "direction": "desc",
        "per_page": 100,
        "page": 1,
    }


@pytest.mark.asyncio
async def test_a_full_page_points_to_the_next_one():
    handlers, _ = _tools()
    fake = FakeRequest([_comment(1, "alice", "x"), _comment(2, "bob", "y")])
    with patch(_SAFE_REQUEST, new=fake):
        answer = await handlers["list_github_repo_review_comments"]("o/r", "2026-12-01", count=2, page=3)
    assert "ask page 4" in answer
    assert fake.calls[0]["params"]["page"] == 3


@pytest.mark.asyncio
async def test_no_comment_answers_in_one_line():
    handlers, _ = _tools()
    with patch(_SAFE_REQUEST, new=FakeRequest([])):
        answer = await handlers["list_github_repo_review_comments"]("o/r", "2026-12-01")
    assert answer == "No inline review comments in o/r since 2026-12-01 (page 1)."


def test_the_tool_asks_for_a_repository_and_a_date():
    _, definitions = _tools()
    assert definitions["list_github_repo_review_comments"].input_schema["required"] == ["repo", "since"]
