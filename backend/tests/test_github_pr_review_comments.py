"""Line comments of a PR review (create_github_pr_review): posted in the review itself, or
nothing posted when one is malformed."""

from unittest.mock import MagicMock, patch

import httpx
import pytest

from app.integrations.providers.github import build_tools

_SAFE_REQUEST = "app.integrations.providers.github._common.safe_request"
REVIEWS = "https://api.github.com/repos/acme/app/pulls/7/reviews"


def _review_tool():
    executor = MagicMock()
    definitions = build_tools("fake-token", executor)
    handler = next(call[0][1] for call in executor.register.call_args_list if call[0][0] == "create_github_pr_review")
    return handler, next(d for d in definitions if d.name == "create_github_pr_review")


class FakeGitHub:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, dict]] = []

    async def __call__(self, client, method, url, provider, action, **kwargs):
        self.calls.append((method, url, kwargs))
        return httpx.Response(200, json={"html_url": "https://github.com/acme/app/pull/7#r1"}), None


def test_the_review_tool_offers_line_comments():
    _, definition = _review_tool()

    comments = definition.input_schema["properties"]["comments"]
    assert comments["items"]["required"] == ["path", "line", "body"]


@pytest.mark.asyncio
async def test_the_line_comments_are_posted_in_the_review():
    review, _ = _review_tool()
    fake = FakeGitHub()
    with patch(_SAFE_REQUEST, new=fake):
        result = await review(
            repo="acme/app",
            pr_number=7,
            event="COMMENT",
            body="summary",
            comments=[
                {"path": "src/a.py", "line": 12, "body": "question: why here?"},
                {"path": "src/b.py", "line": 30, "start_line": 28, "side": "LEFT", "body": "nitpick: dead code"},
            ],
        )

    assert result == "Review submitted (COMMENT) with 2 line comment(s): https://github.com/acme/app/pull/7#r1"
    [(method, url, kwargs)] = fake.calls
    assert (method, url) == ("post", REVIEWS)
    assert kwargs["json"] == {
        "event": "COMMENT",
        "body": "summary",
        "comments": [
            {"path": "src/a.py", "line": 12, "body": "question: why here?", "side": "RIGHT"},
            {"path": "src/b.py", "line": 30, "body": "nitpick: dead code", "side": "LEFT", "start_line": 28},
        ],
    }


@pytest.mark.asyncio
async def test_a_malformed_line_comment_posts_nothing():
    review, _ = _review_tool()
    fake = FakeGitHub()
    with patch(_SAFE_REQUEST, new=fake):
        result = await review(
            repo="acme/app",
            pr_number=7,
            event="COMMENT",
            body="summary",
            comments=[{"path": "src/a.py", "line": 12, "body": "ok"}, {"path": "src/b.py", "body": "no line"}],
        )

    assert result.startswith("Error: comments[1] needs a path, a line number and a body")
    assert fake.calls == []
