"""A gated OpenCTI write says it was only staged in a draft, and names it (#5450).

The draft gate decides to stage a write in a draft (auto-created in an
autonomous run), but the wording of each tool's result says nothing about it:
``delete_opencti_entity`` answered "Entity X deleted." while the entity stayed
live in the graph. The gate now adds one line naming the draft to every result,
success or error, and a delete in a draft reads "staged for deletion".
"""

from __future__ import annotations

from typing import Any
from unittest.mock import patch

import httpx
import pytest

from app.integrations.providers.opencti import build_tools
from app.tools.base import CallableToolExecutor, ToolCall

NOT_APPLIED = "not applied to the live graph"


def _resp(url: str, body: Any, status: int) -> httpx.Response:
    return httpx.Response(status, json=body, request=httpx.Request("POST", url))


def _executor(*, autonomous: bool, scope_headers: dict | None = None, **kwargs: Any) -> CallableToolExecutor:
    executor = CallableToolExecutor()
    build_tools(
        "https://octi.test||static-token",
        executor,
        scope_headers=scope_headers,
        autonomous=autonomous,
        **kwargs,
    )
    return executor


def _opencti(*, fail_delete: bool = False):
    """OpenCTI answering a draft creation, a draft lookup and entity deletes."""

    def answer(headers, query):
        if "draftWorkspaceAdd" in query:
            return {"data": {"draftWorkspaceAdd": {"id": "draft-auto"}}}, 200
        if "draftWorkspace(" in query:
            node = {"id": "draft-user", "name": "Triage", "draft_status": "open"}
            return {"data": {"draftWorkspace": node}}, 200
        if "DeleteEntity" in query:
            if fail_delete:
                body = {"errors": [{"message": "Something went wrong", "extensions": {"code": "UNKNOWN_ERROR"}}]}
                return body, 500
            return {"data": {"stixCoreObjectEdit": {"delete": "x"}}}, 200
        return {"data": {}}, 200

    return answer


async def _drive(executor, calls, answer) -> tuple[list[tuple[str | None, str]], list[str]]:
    sent: list[tuple[str | None, str]] = []

    async def _fake(self, method, url, **kwargs):
        headers = kwargs.get("headers") or {}
        query = (kwargs.get("json") or {}).get("query", "")
        sent.append((headers.get("opencti-draft-id"), query))
        body, status = answer(headers, query)
        return _resp(url, body, status)

    results = []
    with patch.object(httpx.AsyncClient, "request", _fake):
        for name, arguments in calls:
            result = await executor.execute_tool(ToolCall(id=name, name=name, arguments=arguments))
            results.append(result.content)
    return sent, results


@pytest.mark.asyncio
async def test_an_autonomous_delete_names_the_auto_created_draft_and_is_not_applied():
    executor = _executor(autonomous=True)
    sent, results = await _drive(
        executor,
        [
            ("delete_opencti_entity", {"entity_id": "grouping--1"}),
            ("delete_opencti_entity", {"entity_id": "grouping--2"}),
        ],
        _opencti(),
    )
    first, second = results
    assert "Entity grouping--1 staged for deletion." in first
    assert "deleted." not in first.replace("staged for deletion.", "")
    assert "draft-auto" in first and NOT_APPLIED in first
    assert "auto-created for this run" in first
    assert "XTM One Draft - " in first, "the draft's name is given"
    # The delete was sent to the draft, never to the live graph.
    deletes = [d for d, q in sent if "DeleteEntity" in q]
    assert deletes == ["draft-auto", "draft-auto"]
    # The second write names the same draft without saying it was created again.
    assert "draft-auto" in second and NOT_APPLIED in second
    assert "auto-created" not in second
    assert [q for _d, q in sent].count(next(q for _d, q in sent if "draftWorkspaceAdd" in q)) == 1


@pytest.mark.asyncio
async def test_an_error_in_a_draft_names_the_draft():
    executor = _executor(autonomous=True)
    _sent, results = await _drive(
        executor,
        [("delete_opencti_entity", {"entity_id": "grouping--1"})],
        _opencti(fail_delete=True),
    )
    (out,) = results
    assert "draft-auto" in out
    assert "may still be staged there" in out
    assert "staged for deletion" not in out


@pytest.mark.asyncio
async def test_an_interactive_run_names_the_draft_the_user_selected():
    executor = _executor(autonomous=False)
    _sent, results = await _drive(
        executor,
        [
            ("use_opencti_draft", {"draft_id": "draft-user"}),
            ("delete_opencti_entity", {"entity_id": "grouping--1"}),
        ],
        _opencti(),
    )
    assert results[0].startswith("✅ Draft activated"), results[0]
    out = results[1]
    assert 'OpenCTI draft draft-user ("Triage")' in out and NOT_APPLIED in out
    assert "auto-created" not in out


@pytest.mark.asyncio
async def test_a_live_graph_write_keeps_its_wording():
    # Live writes on without a fleet gate: no draft gate, the write is live.
    executor = _executor(autonomous=True, live_writes=True)
    sent, results = await _drive(
        executor,
        [("delete_opencti_entity", {"entity_id": "grouping--1"})],
        _opencti(),
    )
    assert results == ["Entity grouping--1 deleted."]
    assert not any("draftWorkspaceAdd" in q for _d, q in sent)
