# SPDX-License-Identifier: Apache-2.0
"""#7067: a stored assessment never says a product returned data when the run read none from it.

The run keeps, per integration it called, how many calls succeeded
(``AssignmentRun.integration_reads``); the read side corrects a ``true`` flag
the record does not back. No record, or one that cannot tell, corrects nothing.
"""

from __future__ import annotations

import contextlib
import json
import uuid
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.agents import builtin_agents
from app.api.v1 import ctem_metrics
from app.services import background_checkpoint
from app.services.assignment_run_resume import checkpoint_for, checkpoint_id
from app.services.background_checkpoint import TaskCheckpoint, load_task_replay
from app.services.integration_auth_guard import AuthGuardedExecutor, IntegrationAuthGuard
from app.services.sub_agent import update_assignment_run
from app.tools.base import CompositeToolExecutor, ToolCall, ToolDefinition, ToolResult

TASK = "7b0c1f64-70a3-4a0e-9d1a-0c5d6a1e7067"
CTI = ToolDefinition(name="search_reports", description="", source="integration:opencti")
AEV = ToolDefinition(name="search_simulations", description="", source="integration:openaev")
INVENTORY = ToolDefinition(name="search_assets", description="", source="builtin:inventory", own_records=True)
CASES = ToolDefinition(name="get_ctem_case", description="", source="builtin:ctem")
MCP = ToolDefinition(name="graph_query", description="", source="mcp:partner")
CUSTOM = ToolDefinition(name="fetch", description="", source=f"custom:{TASK}")
CONSULT = ToolDefinition(name="consult_agent", description="", source="builtin:handover")


class _Answers:
    def __init__(self, answers: dict[str, ToolResult | str | Exception]) -> None:
        self.answers = answers

    async def execute_tool(self, call: ToolCall) -> ToolResult:
        answer = self.answers.get(call.name, "3 rows")
        if isinstance(answer, Exception):
            raise answer
        return answer if isinstance(answer, ToolResult) else ToolResult(tool_call_id=call.id, content=answer)


async def _recorded(
    *called: ToolDefinition, answers: dict[str, ToolResult | str | Exception] | None = None
) -> IntegrationAuthGuard:
    """The record of a run that called these tools, wired as the assignment path wires it."""
    guard = IntegrationAuthGuard()
    composite = CompositeToolExecutor()
    guard.watch(composite)
    tools = [CTI, AEV, INVENTORY, CASES, MCP, CUSTOM, CONSULT]
    composite.add_tools(tools, AuthGuardedExecutor(_Answers(answers or {}), tools, guard))
    for index, tool in enumerate(called):
        with contextlib.suppress(TimeoutError):
            await composite.execute_tool(ToolCall(id=str(index), name=tool.name, arguments={}))
    return guard


def _run(reads: dict[str, int] | None, failures: list[dict[str, Any]] | None = None) -> Any:
    return SimpleNamespace(integration_reads=reads, integration_auth_failures=failures)


def _stage(**coverage: Any) -> dict[str, Any]:
    return {"stage": "validation", "coverage": {"opencti": True, "openaev": True, "unread": [], **coverage}}


def _briefing(**coverage: Any) -> dict[str, Any]:
    return {"headline": "h", "coverage": {"opencti": True, "openaev": True, **coverage}}


async def test_a_product_the_run_never_called_is_read_back_as_not_queried() -> None:
    guard = await _recorded(AEV, INVENTORY)
    out = ctem_metrics._apply_coverage(_run(guard.integration_reads()), _stage())
    assert out["coverage"] == {
        "opencti": False,
        "openaev": True,
        "unread": ["opencti: not queried in this run"],
    }


async def test_a_run_that_read_both_products_is_unchanged() -> None:
    guard = await _recorded(AEV, CTI)
    assert ctem_metrics._apply_coverage(_run(guard.integration_reads()), _stage()) == _stage()


@pytest.mark.parametrize(
    "failed",
    [
        "Error: 500 Internal Server Error",
        "GraphQL error in 'reports': unknown argument",
        ToolResult(tool_call_id="0", content="limit is out of range", is_error=True),
        TimeoutError("no answer"),
    ],
    ids=["500", "graphql", "flagged", "timeout"],
)
async def test_a_product_whose_only_call_failed_returned_no_data(failed: Any) -> None:
    guard = await _recorded(CTI, AEV, answers={CTI.name: failed})
    assert guard.integration_reads() == {"opencti": 0, "openaev": 1}
    out = ctem_metrics._apply_coverage(_run(guard.integration_reads()), _stage())
    assert out["coverage"]["opencti"] is False
    assert out["coverage"]["unread"] == ["opencti: no call to it succeeded in this run"]


async def test_the_count_of_answers_keeps_its_meaning_for_its_readers() -> None:
    guard = await _recorded(CTI, answers={CTI.name: "Error: 500 Internal Server Error"})
    assert guard.answered_calls("opencti") == 1


@pytest.mark.parametrize("other", [MCP, CUSTOM, CONSULT, CASES], ids=lambda t: t.source.split(":")[0] + "-" + t.name)
async def test_data_that_may_have_come_another_way_concludes_nothing(other: ToolDefinition) -> None:
    guard = await _recorded(AEV, other)
    assert guard.integration_reads() is None
    assert ctem_metrics._apply_coverage(_run(None), _stage()) == _stage()


def test_an_integration_that_is_not_a_suite_product_concludes_nothing() -> None:
    assert ctem_metrics._apply_coverage(_run({"openaev": 2, "openapi": 1}), _stage()) == _stage()


def test_a_run_stored_without_the_record_is_unchanged() -> None:
    assert ctem_metrics._apply_coverage(_run(None), _stage()) == _stage()
    assert ctem_metrics._apply_coverage(SimpleNamespace(), _stage()) == _stage()


def test_a_flag_already_false_is_left_as_it_is() -> None:
    parsed = _stage(opencti=False)
    assert ctem_metrics._apply_coverage(_run({"openaev": 1}), parsed) == _stage(opencti=False)


def test_a_product_already_listed_is_not_listed_twice() -> None:
    line = ctem_metrics._apply_coverage(_run({"openaev": 1}), _stage(unread=["OpenCTI: group not loaded"]))
    assert line["coverage"]["opencti"] is False
    assert line["coverage"]["unread"] == ["OpenCTI: group not loaded"]
    mine = {"product": "opencti", "source": "reports", "reason": "timeout"}
    entry = ctem_metrics._apply_coverage(_run({"openaev": 1}), _briefing(unread=[mine]))
    assert entry["coverage"]["unread"] == [mine]


def test_an_entry_is_written_in_the_shape_its_schema_declares() -> None:
    out = ctem_metrics._apply_coverage(_run({"openaev": 1}), _briefing())
    assert out["coverage"]["unread"] == [
        {"product": "opencti", "source": "every read", "reason": "not queried in this run"}
    ]


def test_an_auth_failure_is_not_listed_twice_in_a_stage_assessment() -> None:
    refused = [{"integration": "openaev", "status": "403", "first_tool": "t", "tools": ["t"]}]
    listed = ctem_metrics._apply_coverage(_run(None, refused), _stage(unread=["openaev: error"]))
    assert listed["coverage"]["unread"] == ["openaev: error"]
    added = ctem_metrics._apply_coverage(_run({"openaev": 0, "opencti": 1}, refused), _stage())
    assert added["coverage"]["unread"] == ["openaev: this account is not allowed to make this call (403)"]
    assert added["coverage"]["openaev"] is False
    assert added["coverage"]["partial"] == []


class _Redis:
    def __init__(self) -> None:
        self.store: dict[str, str] = {}

    async def set(self, key: str, value: str, ex: int | None = None) -> None:
        self.store[key] = value

    async def get(self, key: str) -> str | None:
        return self.store.get(key)


@pytest.fixture
def redis(monkeypatch: pytest.MonkeyPatch) -> _Redis:
    fake = _Redis()
    monkeypatch.setattr(background_checkpoint, "_redis", AsyncMock(return_value=fake))
    return fake


@pytest.mark.parametrize("path", ["assignment", "delegated"])
async def test_a_resumed_run_keeps_what_it_read_before_the_cut(redis: _Redis, path: str) -> None:
    run_id = uuid.UUID(TASK)
    if path == "assignment":
        checkpoint, key = checkpoint_for(run_id, replay=None, attempt=1), str(checkpoint_id(run_id))
    else:
        checkpoint, key = TaskCheckpoint(run_id, attempt=1), str(run_id)
    checkpoint.read_record = await _recorded(CTI)
    await checkpoint._write([])

    replay = await load_task_replay(key)
    resumed = await _recorded(AEV)
    resumed.restore_reads(replay.integration_reads)
    assert resumed.integration_reads() == {"opencti": 1, "openaev": 1}


async def test_a_resume_from_a_checkpoint_without_the_record_concludes_nothing(redis: _Redis) -> None:
    redis.store[background_checkpoint.checkpoint_key(TASK)] = json.dumps({"turn_id": "attempt-1", "entries": []})
    replay = await load_task_replay(TASK)
    assert replay.resumed.found
    resumed = await _recorded(AEV)
    resumed.restore_reads(replay.integration_reads)
    assert resumed.integration_reads() is None


async def test_a_delegated_run_stores_the_record_of_its_turn() -> None:
    row = SimpleNamespace(status="running", assignment_id=uuid.UUID(TASK), integration_reads=None)
    found = MagicMock()
    found.scalar_one_or_none.return_value = row
    db = MagicMock()
    db.execute = AsyncMock(return_value=found)
    guard = await _recorded(AEV)
    await update_assignment_run(db, TASK, "completed", integration_reads=guard.integration_reads())
    assert row.integration_reads == {"openaev": 1}


def test_both_schemas_say_when_a_flag_is_true() -> None:
    for schema in (builtin_agents._STAGE_ASSESSMENT_SCHEMA, builtin_agents._EXPOSURE_BRIEFING_SCHEMA):
        flags = schema["properties"]["coverage"]["properties"]
        assert flags["opencti"]["description"] == flags["openaev"]["description"] == builtin_agents._COVERAGE_FLAG
