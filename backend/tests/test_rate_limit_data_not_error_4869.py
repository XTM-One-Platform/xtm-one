"""A rate-limit phrase quoted in a SUCCESSFUL result's data is not a failure (#4869).

``looks_like_tool_error`` searched the first line of a result for "rate limit
exceeded" / "too many requests". A one-line JSON answer (``get_ctem_case``'s
``_dump``) has its whole document on that line, so a case note quoting an
upstream rate limit stamped the read as failed; and a ``get_github_issue``
result whose first line is an issue title quoting the phrase did the same.
Both were recorded as ``tool_error`` frictions and fed the error brake. No
phrase is read any more: a failure opens with ``Error: `` or is flagged.
"""

from __future__ import annotations

import json

import pytest

from app.services.builtin_tools import ctem_cases
from app.tools import agent_loop as al
from app.tools.base import (
    CallableToolExecutor,
    ToolCall,
    is_error_shaped_result,
    looks_like_tool_error,
)

_CASE = {
    "id": "case-1",
    "status": "waiting_decision",
    "history": [
        {"reason": 'Advanced Hunting answered "rate limit exceeded" on all 4 attempts'},
        {"reason": "the hunt was retried after Too Many Requests from the API"},
    ],
    "note": "all fine",
}

_ISSUE_RESULT = (
    'Issue #4869: fix(tools): a successful JSON result quoting "rate limit exceeded" '
    "in its data is not classified as an error\n"
    "State: open\nAuthor: SamuelHassine\n\nBody: ..."
)


@pytest.mark.parametrize(
    "content",
    [
        ctem_cases._dump(_CASE),
        json.dumps({"id": "x", "note": "upstream said too many requests"}),
        json.dumps([{"title": "rate limit exceeded on the NVD feed"}]),
        json.dumps({"message": 'Case note added: "rate limit exceeded" seen twice'}),
        _ISSUE_RESULT,
        'Issue #4869: fix(tools): quoting "rate limit exceeded"',
        "Title: Too many requests from the scanner\nStatus: open",
    ],
    ids=["ctem-case", "nested-note", "json-array", "json-message-data", "issue", "issue-one-line", "labelled-title"],
)
def test_a_quoted_rate_limit_phrase_is_data(content: str) -> None:
    assert looks_like_tool_error(content) is False
    assert is_error_shaped_result(content) is False


@pytest.mark.parametrize(
    "content",
    [
        "Error: GitHub API error: 429 Too Many Requests",
        "Tool 'x' failed with error: rate limit exceeded",
        '{"error": true, "message": "rate limit exceeded"}',
        "429 Too Many Requests",
    ],
)
def test_a_failed_call_that_states_a_rate_limit_is_an_error(content: str) -> None:
    assert is_error_shaped_result(content) is True


@pytest.mark.parametrize(
    "content",
    [
        '{"message": "API rate limit exceeded for installation 42"}',
        "API rate limit exceeded for installation",
        "upstream returned rate_limit_exceeded",
        "Limite de requêtes dépassée",
    ],
)
def test_a_rate_limit_sentence_alone_does_not_say_the_call_failed(content: str) -> None:
    """In any language: the executor or the tool server says it, never the words."""
    assert is_error_shaped_result(content) is False


@pytest.mark.asyncio
@pytest.mark.parametrize("content", [ctem_cases._dump(_CASE), _ISSUE_RESULT], ids=["ctem-case", "issue"])
async def test_the_call_is_not_failed_and_records_no_friction(monkeypatch: pytest.MonkeyPatch, content: str) -> None:
    recorded: list[tuple[str, str]] = []
    import app.services.frictions as frictions

    monkeypatch.setattr(frictions, "note_tool_error", lambda name, text, _kind=None: recorded.append((name, text)))
    executor = CallableToolExecutor()

    async def _handler() -> str:
        return content

    executor.register("get_ctem_case", _handler)
    call = ToolCall(id="c1", name="get_ctem_case", arguments={})
    result = await executor.execute_tool(call)
    assert result.is_error is False
    al._log_tool_result(call, result)
    assert recorded == []
