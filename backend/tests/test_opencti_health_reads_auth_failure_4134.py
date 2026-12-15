"""#4134: an OpenCTI health read refused for authentication is recorded by the
run's auth guard.

The health reads used to put a section label in front of the rendered GraphQL
error ("Data completeness: GraphQL error in '...': You must be logged in ...
[AUTH_REQUIRED] ..."). With the label first, ``is_auth_failure_result`` read the
result as data, ``AuthGuardedExecutor`` called ``note_answer`` and the run's
coverage put opencti in ``readable`` while nothing was read.
"""

from __future__ import annotations

from typing import Any

import pytest
from app.integrations.providers.opencti import build_tools, health_reads
from app.integrations.providers.opencti._common import \
    _describe_graphql_failure
from app.services.integration_auth_guard import (AuthGuardedExecutor,
                                                 IntegrationAuthGuard)
from app.tools.base import (CallableToolExecutor, ToolCall,
                            is_auth_failure_result, looks_like_tool_error)

TOKEN = "https://demo.opencti.io||test-token"

_AUTH_REQUIRED = [
    {
        "message": "You must be logged in to do this.",
        "extensions": {"code": "AUTH_REQUIRED", "data": {"http_status": 401}},
    }
]

#: Every health read of the module (#4134: each call site that labelled its error).
HEALTH_READS = (
    "list_opencti_connector_states",
    "list_opencti_feed_states",
    "list_opencti_playbook_states",
    "list_opencti_background_tasks",
    "get_opencti_managers",
    "get_opencti_platform_queues",
    "list_opencti_stream_consumers",
    "get_opencti_licence",
    "get_opencti_data_health",
    "get_opencti_data_completeness",
    "get_opencti_error_rate",
)


def _rendered(operation: str = "HealthCompleteness") -> str:
    return _describe_graphql_failure(_AUTH_REQUIRED, operation, "stixCoreObjectsNumber", "query", identity_refused=True)


class _Refused:
    """Every query answers OpenCTI's AUTH_REQUIRED failure, as ``_graphql`` renders it."""

    async def __call__(
        self, client: Any, base_url: str, headers: Any, query: str, variables: dict[str, Any] | None = None
    ) -> tuple[dict[str, Any], str | None]:
        return {}, _rendered()


class _RefusedAfterTotal:
    """The completeness total answers, the first filtered count is refused."""

    def __init__(self) -> None:
        self.calls = 0

    async def __call__(
        self, client: Any, base_url: str, headers: Any, query: str, variables: dict[str, Any] | None = None
    ) -> tuple[dict[str, Any], str | None]:
        self.calls += 1
        if self.calls == 1:
            return {"stixCoreObjectsNumber": {"total": 10, "count": 10}}, None
        return {}, _rendered()


def _guarded(monkeypatch: pytest.MonkeyPatch, fake: Any) -> tuple[IntegrationAuthGuard, AuthGuardedExecutor]:
    monkeypatch.setattr(health_reads, "_graphql", fake)
    inner = CallableToolExecutor()
    defs = build_tools(TOKEN, inner)
    guard = IntegrationAuthGuard()
    return guard, AuthGuardedExecutor(inner, defs, guard)


def test_the_rendered_failure_is_long_and_classified_unlabelled() -> None:
    rendered = _rendered()
    assert len(rendered) > 300
    assert is_auth_failure_result(rendered)


def test_a_section_label_in_front_of_a_graphql_auth_failure_is_still_classified() -> None:
    """Defence in depth in base.py: any provider labelling its own GraphQL error."""
    assert is_auth_failure_result("Data completeness: " + _rendered())
    assert is_auth_failure_result("Objects created: " + _rendered("HealthDataSeries"))


def test_a_labelled_graphql_error_that_is_not_an_auth_failure_is_not_one() -> None:
    other = _describe_graphql_failure(
        [{"message": "Cannot query field 'consumers'", "extensions": {"code": "GRAPHQL_VALIDATION_FAILED"}}],
        "HealthStreams",
        "streamCollections",
        "query",
    )
    assert not is_auth_failure_result("Streams: " + other)
    # A label followed by prose quoting the words stays data.
    assert not is_auth_failure_result("Title: unauthorized access report - " + "x" * 400)


@pytest.mark.parametrize("name", HEALTH_READS)
async def test_every_health_read_refused_for_authentication_is_recorded_on_the_run(
    monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    guard, executor = _guarded(monkeypatch, _Refused())

    result = await executor.execute_tool(ToolCall(id="c", name=name, arguments={}))

    assert looks_like_tool_error(result.content), result.content
    assert result.content.startswith("GraphQL error in '"), result.content
    assert result.auth_failure_recorded == "opencti 401"
    assert [(f["integration"], f["status"], f["first_tool"]) for f in guard.failures()] == [("opencti", "401", name)]
    coverage = guard.coverage()
    assert coverage["rejected"] == ["opencti"]
    assert "opencti" not in coverage["readable"]


async def test_a_completeness_count_refused_after_the_total_is_the_whole_result(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    guard, executor = _guarded(monkeypatch, _RefusedAfterTotal())

    result = await executor.execute_tool(ToolCall(id="c", name="get_opencti_data_completeness", arguments={}))

    assert result.content.startswith("GraphQL error in '")
    assert result.content.endswith("(Data completeness)")
    assert guard.coverage()["rejected"] == ["opencti"]


async def test_the_next_opencti_call_is_refused_by_the_guard(monkeypatch: pytest.MonkeyPatch) -> None:
    guard, executor = _guarded(monkeypatch, _Refused())

    await executor.execute_tool(ToolCall(id="1", name="get_opencti_data_completeness", arguments={}))
    refused = await executor.execute_tool(ToolCall(id="2", name="get_opencti_licence", arguments={}))

    assert refused.refused and refused.is_error
    assert guard.refused_calls == 1


async def test_a_plain_refusal_text_keeps_its_label(monkeypatch: pytest.MonkeyPatch) -> None:
    """A non-error-shaped answer ("Forbidden access") still reads "<Section>: <text>"."""
    monkeypatch.setattr(health_reads, "_graphql", _ForbiddenText())
    executor = CallableToolExecutor()
    build_tools(TOKEN, executor)
    result = await executor.execute_tool(ToolCall(id="c", name="get_opencti_licence", arguments={}))
    assert result.content == "Licence: Forbidden access"


class _ForbiddenText:
    async def __call__(
        self, client: Any, base_url: str, headers: Any, query: str, variables: dict[str, Any] | None = None
    ) -> tuple[dict[str, Any], str | None]:
        return {}, "Forbidden access"
