# SPDX-License-Identifier: Apache-2.0
"""A tool's answer keeps the kind of the failure it quotes (#6761).

Most providers write their own words around the error of a request, which leaves
a plain text without its kind. What stopped the call is then read from the
failures of the call itself, never from the wording of the answer.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable

import pytest

from app.core.failures import FailureKind, failure, noting_failures, quoted_kind
from app.tools.base import CallableToolExecutor, ToolCall, ToolHandler, ToolResult

SERVER_ERROR = "Error: Acme server error (500) while trying to read the rows."


async def _answer(handler: ToolHandler) -> ToolResult:
    executor = CallableToolExecutor()
    executor.register("read_rows", handler)
    return await executor.execute_tool(ToolCall(id="1", name="read_rows", arguments={}))


@pytest.mark.parametrize(
    "wrap",
    [
        lambda err: err,
        lambda err: f"{err}\nNothing was written.",
        lambda err: f"Error: could not read the rows ({err.removeprefix('Error: ')})",
        lambda err: ToolResult(tool_call_id="", content=f"{err} Retry later.", is_error=True),
    ],
)
async def test_an_answer_that_quotes_a_failure_of_its_call_has_its_kind(
    wrap: Callable[[str], str | ToolResult],
) -> None:
    async def _read() -> str | ToolResult:
        return wrap(failure(SERVER_ERROR, 500))

    result = await _answer(_read)
    assert result.is_error and result.failure_kind is FailureKind.SERVER_ERROR


async def test_a_failure_of_a_task_the_call_started_counts() -> None:
    async def _request() -> str:
        return failure(SERVER_ERROR, 503)

    async def _read() -> str:
        (err,) = await asyncio.gather(_request())
        return f"{err}\nNothing was written."

    assert (await _answer(_read)).failure_kind is FailureKind.UNAVAILABLE


async def test_an_answer_that_quotes_none_has_no_kind() -> None:
    """A request that failed and was tried again says nothing of the refusal that follows."""

    async def _read() -> str:
        failure(SERVER_ERROR, 500)
        return "Error: HTTP 500 is a word of this text, the row has no such column."

    result = await _answer(_read)
    assert result.is_error and result.failure_kind is None


async def test_a_success_has_no_kind_whatever_it_quotes() -> None:
    async def _read() -> str:
        return f"Page created. Its icon was not set: {failure(SERVER_ERROR, 500)}"

    result = await _answer(_read)
    assert not result.is_error and result.failure_kind is None


def test_the_last_failure_quoted_wins_and_nothing_is_noted_outside_a_call() -> None:
    with noting_failures() as noted:
        failure("Error: throttled", 429)
        failure("Error: not found", 404)
        failure("Error: no kind", None)
    failure("Error: later", 500)
    assert [failed.kind for failed in noted] == [FailureKind.THROTTLED, FailureKind.REFUSED]
    assert quoted_kind("Error: throttled, then not found", noted) is FailureKind.REFUSED
    assert quoted_kind("Error: later", noted) is None
