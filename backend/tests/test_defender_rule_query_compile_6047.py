"""#6047: validate compiles the detection rule query for its schedule and quotes Graph's error whole.

1. Near real time (period "0"): the streaming engine refuses constructs advanced hunting compiles
   (a dynamic([...]) literal bound by let, format_datetime()): create and validate refuse them,
   naming the construct and the alternative, nothing written.
2. A scheduled rule: validate compiles the query through runHuntingQuery (``| take 0``) and a 400
   (unknown column, bad format string) is not applicable with the compile error.
3. A refused Graph call quotes ``error.message`` whole (up to 2,000 characters), never cut at 300.
"""

from __future__ import annotations

from typing import Any

import pytest

from app.integrations.providers import defender as df
from tests.test_defender_detection_rules import _QUERY, _STORED_RULE, _call, _executor, _Graph, _Response

_LET_DYNAMIC = (
    'let Names = dynamic(["a.dll","b.dll"]); DeviceImageLoadEvents | where FileName in~ (Names) '
    "| project Timestamp, DeviceId, ReportId"
)
_FORMAT_DATETIME = (
    'DeviceProcessEvents | extend Day = format_datetime(Timestamp, "yyyy-MM-dd") '
    "| project Timestamp, DeviceId, ReportId, Day"
)


async def _create(executor: Any, **overrides: Any) -> str:
    arguments: dict[str, Any] = {
        "display_name": "NRT rule",
        "query": _QUERY,
        "alert_title": "NRT title",
        "category": "Execution",
        **overrides,
    }
    return await _call(executor, "create_defender_detection_rule", **arguments)


def _hunting(graph: _Graph) -> list[dict[str, Any]]:
    return [c for c in graph.calls if c["url"].endswith("/runHuntingQuery")]


@pytest.mark.asyncio
@pytest.mark.parametrize("validate", [True, False])
async def test_nrt_refuses_a_let_bound_dynamic_literal(monkeypatch: pytest.MonkeyPatch, validate: bool) -> None:
    graph = _Graph()
    executor = _executor(monkeypatch, graph)

    answer = await _create(executor, period="0", query=_LET_DYNAMIC, validate=validate)

    assert answer.startswith("Error: Defender cannot apply"), answer
    assert "dynamic([...])" in answer and "near-real-time" in answer
    assert 'in~ ("a.dll", "b.dll")' in answer and "1H" in answer
    assert all(c["method"] != "post" or c["url"].endswith("/runHuntingQuery") for c in graph.calls)
    assert not any(c["url"].endswith("/detectionRules") and c["method"] == "post" for c in graph.calls)


@pytest.mark.asyncio
async def test_nrt_refuses_format_datetime(monkeypatch: pytest.MonkeyPatch) -> None:
    graph = _Graph()
    executor = _executor(monkeypatch, graph)

    answer = await _create(executor, period="0", query=_FORMAT_DATETIME, validate=True)

    assert answer.startswith("Error: Defender cannot apply"), answer
    assert "format_datetime()" in answer


@pytest.mark.asyncio
async def test_the_same_query_on_an_hourly_schedule_is_not_refused_by_the_nrt_table(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    graph = _Graph((200, {"value": []}), (200, {"results": []}))
    executor = _executor(monkeypatch, graph)

    answer = await _create(executor, period="1H", query=_LET_DYNAMIC, validate=True)

    assert answer.startswith("Applicable"), answer
    assert "compiles in advanced hunting" in answer
    sent = _hunting(graph)
    assert len(sent) == 1 and sent[0]["json"]["Query"].endswith("| take 0")


def test_a_construct_inside_a_string_is_not_a_problem() -> None:
    query = 'DeviceEvents | where ProcessCommandLine has "format_datetime(" | project Timestamp, DeviceId, ReportId'

    assert df._nrt_query_problems(query) == []


@pytest.mark.asyncio
async def test_a_scheduled_query_that_does_not_compile_is_not_applicable(monkeypatch: pytest.MonkeyPatch) -> None:
    error = {
        "error": {
            "code": "BadRequest",
            "message": "Query could not be parsed at 'NoSuchColumn' on line [1,30]: SemanticError: "
            "'where' operator: Failed to resolve scalar expression named 'NoSuchColumn'",
        }
    }
    graph = _Graph((200, {"value": []}), (400, error))
    executor = _executor(monkeypatch, graph)

    answer = await _create(
        executor, period="1H", query="DeviceEvents | where NoSuchColumn == 1 | project Timestamp", validate=True
    )

    assert answer.startswith("Error: Defender cannot apply"), answer
    assert "does not compile in advanced hunting" in answer and "NoSuchColumn" in answer
    assert not any(c["url"].endswith("/detectionRules") and c["method"] == "post" for c in graph.calls)


@pytest.mark.asyncio
async def test_validate_says_the_nrt_engine_itself_was_not_reached(monkeypatch: pytest.MonkeyPatch) -> None:
    graph = _Graph((200, {"value": []}), (200, {"results": []}))
    executor = _executor(monkeypatch, graph)

    answer = await _create(executor, period="0", validate=True)

    assert answer.startswith("Applicable"), answer
    assert "near real time" in answer and "only at the write" in answer
    assert "Defender accepts" not in answer


@pytest.mark.asyncio
async def test_update_to_nrt_checks_the_stored_query(monkeypatch: pytest.MonkeyPatch) -> None:
    stored = {**_STORED_RULE, "queryCondition": {"queryText": _LET_DYNAMIC}}
    graph = _Graph((200, stored))
    executor = _executor(monkeypatch, graph)

    answer = await _call(executor, "update_defender_detection_rule", rule_id="72", period="0", validate=True)

    assert answer.startswith("Error: Defender cannot apply"), answer
    assert "dynamic([...])" in answer
    assert all(c["method"] != "patch" for c in graph.calls)


@pytest.mark.asyncio
async def test_update_of_the_query_compiles_it_on_validate(monkeypatch: pytest.MonkeyPatch) -> None:
    error = {"error": {"code": "BadRequest", "message": "SemanticError: invalid format string 'yyyy-QQ'"}}
    graph = _Graph((200, _STORED_RULE), (400, error))
    executor = _executor(monkeypatch, graph)

    answer = await _call(
        executor, "update_defender_detection_rule", rule_id="72", query=_FORMAT_DATETIME, validate=True
    )

    assert answer.startswith("Error: Defender cannot apply"), answer
    assert "invalid format string" in answer
    assert all(c["method"] != "patch" for c in graph.calls)


def test_the_graph_error_message_is_quoted_whole() -> None:
    message = "The query cannot be used for a near-real-time (NRT) detection. " + "x" * 1500 + " at 1:28 END"
    resp = _Response(400, {"error": {"code": "BadRequest", "message": message}})

    _, quoted, _ = df._graph_error_fields(resp)

    assert len(message) > 1200
    assert quoted == message and quoted.endswith("END")
