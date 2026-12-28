"""Integration auth failures of an assignment run (#1454).

* A rejected credential (401) is recorded and its integration is not called
  again in the run; a 403 is recorded per tool and the integration's other
  tools stay callable; a clean run records nothing.
* The coverage notice says which integrations were readable.
* The report-only auth notice of a company-managed assignment with no owner
  is stored for the run's user.
"""

from __future__ import annotations

import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.services.assignment_engine import _report_unquarantined_auth_failure
from app.services.integration_auth_guard import AuthGuardedExecutor, IntegrationAuthGuard
from app.tools.base import ToolCall, ToolDefinition, ToolResult


def _defn(name: str, provider: str) -> ToolDefinition:
    return ToolDefinition(name=name, description=name, source=f"integration:{provider}")


class _Inner:
    def __init__(self, answers: dict[str, str]) -> None:
        self.answers = answers
        self.calls: list[str] = []
        self.refusals = {"some_refused": "no"}
        self.file_context: object = None

    async def execute_tool(self, call: ToolCall) -> ToolResult:
        self.calls.append(call.name)
        return ToolResult(tool_call_id=call.id, content=self.answers[call.name])


def _guarded(
    answers: dict[str, str], defs: list[ToolDefinition]
) -> tuple[IntegrationAuthGuard, _Inner, AuthGuardedExecutor]:
    guard = IntegrationAuthGuard()
    inner = _Inner(answers)
    return guard, inner, AuthGuardedExecutor(inner, defs, guard)


@pytest.mark.asyncio
async def test_both_credentials_rejected_degrades_with_no_coverage_and_stops_calls() -> None:
    defs = [
        _defn("list_opencti_reports", "opencti"),
        _defn("list_opencti_indicators", "opencti"),
        _defn("list_openaev_scenarios", "openaev"),
    ]
    answers = {
        "list_opencti_reports": "Error: 401 Unauthorized - token rejected",
        "list_opencti_indicators": "never sent",
        "list_openaev_scenarios": "Error: authentication failed, the token is invalid",
    }
    guard, inner, executor = _guarded(answers, defs)

    await executor.execute_tool(ToolCall(id="1", name="list_opencti_reports", arguments={}))
    refused = await executor.execute_tool(ToolCall(id="2", name="list_opencti_indicators", arguments={}))
    await executor.execute_tool(ToolCall(id="3", name="list_openaev_scenarios", arguments={}))
    await executor.execute_tool(ToolCall(id="4", name="list_openaev_scenarios", arguments={}))

    # No call is sent to an integration after its credential was rejected.
    assert inner.calls == ["list_opencti_reports", "list_openaev_scenarios"]
    assert refused.is_error and refused.refused
    assert "not called" in refused.content
    assert guard.refused_calls == 2
    failures = guard.failures()
    assert [(f["integration"], f["status"], f["first_tool"]) for f in failures] == [
        ("opencti", "401", "list_opencti_reports"),
        ("openaev", "401", "list_openaev_scenarios"),
    ]
    assert guard.coverage() == {
        "readable": [],
        "partial": [],
        "forbidden": [],
        "rejected_after_reads": [],
        "rejected": ["openaev", "opencti"],
    }
    assert guard.unreadable()
    notice = guard.coverage_notice()
    assert "degraded" in notice
    assert "Readable: none." in notice


@pytest.mark.asyncio
async def test_forbidden_on_some_endpoints_keeps_the_rest_readable() -> None:
    defs = [_defn("list_openaev_findings", "openaev"), _defn("list_openaev_scenarios", "openaev")]
    answers = {
        "list_openaev_findings": "Error: OpenAEV API returned 403 Forbidden: permission denied for GET /api/findings",
        "list_openaev_scenarios": '[{"id": "s1"}]',
    }
    guard, inner, executor = _guarded(answers, defs)

    await executor.execute_tool(ToolCall(id="1", name="list_openaev_findings", arguments={}))
    ok = await executor.execute_tool(ToolCall(id="2", name="list_openaev_scenarios", arguments={}))

    assert not ok.is_error
    assert inner.calls == ["list_openaev_findings", "list_openaev_scenarios"]
    assert guard.failures() == [
        {
            "integration": "openaev",
            "status": "403",
            "first_tool": "list_openaev_findings",
            "tools": ["list_openaev_findings"],
            "readable": True,
        }
    ]
    assert guard.coverage()["partial"] == ["openaev"]
    assert not guard.unreadable()
    assert "forbidden (403) on list_openaev_findings" in guard.coverage_notice()


@pytest.mark.asyncio
async def test_rejected_on_first_call_is_still_unreadable() -> None:
    """#4146 regression: a 401 with no prior answer reads nothing."""
    defs = [_defn("get_opencti_draft", "opencti")]
    guard, _inner, executor = _guarded({"get_opencti_draft": "Error: 401 Unauthorized - token rejected"}, defs)

    await executor.execute_tool(ToolCall(id="1", name="get_opencti_draft", arguments={}))

    cov = guard.coverage()
    assert cov["rejected"] == ["opencti"]
    assert cov["rejected_after_reads"] == []
    assert guard.unreadable()
    assert guard.failures()[0]["readable"] is False
    assert "Credential rejected (401), no data read: opencti." in guard.coverage_notice()


@pytest.mark.asyncio
async def test_rejected_after_answers_is_partial_not_unreadable() -> None:
    """#4146: reads that answered before a 401 count; the run is not unreadable."""
    defs = [_defn("get_opencti_draft", "opencti"), _defn("add_opencti_object", "opencti")]
    answers = {
        "get_opencti_draft": '{"id": "d1"}',
        "add_opencti_object": "Error: 401 Unauthorized - token rejected",
    }
    guard, inner, executor = _guarded(answers, defs)

    for i in range(3):
        await executor.execute_tool(ToolCall(id=str(i), name="get_opencti_draft", arguments={}))
    await executor.execute_tool(ToolCall(id="3", name="add_opencti_object", arguments={}))
    refused = await executor.execute_tool(ToolCall(id="4", name="get_opencti_draft", arguments={}))

    # The guard still stops calling the integration after the 401.
    assert refused.refused
    assert inner.calls == ["get_opencti_draft"] * 3 + ["add_opencti_object"]
    assert guard.answered_calls("opencti") == 3
    cov = guard.coverage()
    assert cov["rejected"] == []
    assert cov["rejected_after_reads"] == ["opencti"]
    assert not guard.unreadable()
    record = guard.coverage_record()
    assert record["degraded"] is True and record["unreadable"] is False
    assert guard.failures()[0]["readable"] is True
    notice = guard.coverage_notice()
    assert "no data read" not in notice
    assert "Credential rejected (401) after 3 successful calls: opencti; later calls not made." in notice


def test_rejected_after_reads_by_direct_record() -> None:
    """The acceptance case of #4146 on the guard itself."""
    guard = IntegrationAuthGuard()
    guard.note_call("opencti")
    for _ in range(3):
        guard.note_answer("opencti")
    guard.record("opencti", "add_opencti_object", "Error: 401 Unauthorized")
    assert guard.coverage()["rejected_after_reads"] == ["opencti"]
    assert not guard.unreadable()
    assert guard.coverage_record()["degraded"] is True


@pytest.mark.parametrize(
    ("after_refresh", "advice", "other"),
    [(False, "Re-authorize the integration(s)", "could not refresh"), (True, "could not refresh", "Re-authorize")],
)
def test_the_advice_for_a_credential_rejected_after_reads(after_refresh: bool, advice: str, other: str) -> None:
    """#7005: only a credential the platform tried to refresh gets the refresh line."""
    guard = IntegrationAuthGuard()
    guard.note_call("github")
    guard.note_answer("github")
    guard.record("github", "merge_github_branch", "Error: GitHub API error: 401", after_refresh=after_refresh)
    notice = guard.coverage_notice()
    assert advice in notice
    assert other not in notice


_CONFLICT = "Error: merging 'main' into 'feature' of o/r conflicts, so nothing was merged."


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "answer",
    [
        _CONFLICT + '\n    | raise HTTPException(status_code=401, detail="no")',
        _CONFLICT + '\nraise HTTPException(status_code=401, detail="no")',
        "Error: merging 'main' into 'fix/unauthorized-webhooks' of o/r conflicts, so nothing was merged.",
    ],
)
async def test_an_error_quoting_a_401_leaves_the_integration_callable(answer: str) -> None:
    """#7005: the run that met a merge conflict still holds a working credential."""
    defs = [_defn("merge_github_branch", "github"), _defn("get_github_file", "github")]
    guard, inner, executor = _guarded({"merge_github_branch": answer, "get_github_file": "text"}, defs)

    await executor.execute_tool(ToolCall(id="1", name="merge_github_branch", arguments={}))
    after = await executor.execute_tool(ToolCall(id="2", name="get_github_file", arguments={}))

    assert inner.calls == ["merge_github_branch", "get_github_file"]
    assert after.content == "text"
    assert guard.failures() == []
    assert guard.coverage_notice() == ""


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "answer",
    [
        "Error: GitHub API error: 401",
        "Error: GitHub API error: 401\nCheck the token of the integration.",
        "Error: the request failed.\nGitHub API error: 401 Bad credentials",
    ],
)
async def test_a_real_rejection_still_closes_the_integration(answer: str) -> None:
    defs = [_defn("merge_github_branch", "github"), _defn("get_github_file", "github")]
    guard, inner, executor = _guarded({"merge_github_branch": answer, "get_github_file": "text"}, defs)

    await executor.execute_tool(ToolCall(id="1", name="merge_github_branch", arguments={}))
    after = await executor.execute_tool(ToolCall(id="2", name="get_github_file", arguments={}))

    assert inner.calls == ["merge_github_branch"]
    assert after.refused
    assert guard.failures_of("github") == "401"


@pytest.mark.asyncio
async def test_valid_tokens_leave_no_flag() -> None:
    defs = [_defn("list_opencti_reports", "opencti")]
    guard, _inner, executor = _guarded({"list_opencti_reports": '{"reports": []}'}, defs)
    await executor.execute_tool(ToolCall(id="1", name="list_opencti_reports", arguments={}))
    assert guard.failures() == []
    assert guard.coverage_notice() == ""


@pytest.mark.asyncio
async def test_non_integration_tools_pass_through_and_attributes_are_the_inner_executor() -> None:
    guard, inner, executor = _guarded({"other": "Error: 401 Unauthorized"}, [])
    await executor.execute_tool(ToolCall(id="1", name="other", arguments={}))
    assert guard.failures() == []
    assert executor.refusals == {"some_refused": "no"}
    executor.file_context = "ctx"
    assert inner.file_context == "ctx"


@pytest.mark.asyncio
async def test_company_managed_no_owner_notice_is_stored_for_the_run_user() -> None:
    assignment = MagicMock()
    assignment.id = uuid.uuid4()
    assignment.name = "Weekly stage analyst"
    assignment.user_id = None
    assignment.is_company_managed = True
    agent = MagicMock()
    agent.id = uuid.uuid4()
    agent.name = "Stage analyst"
    run_user = uuid.uuid4()

    db = MagicMock()
    db.add = MagicMock()
    db.flush = AsyncMock()
    nested = MagicMock()
    nested.__aenter__ = AsyncMock(return_value=None)
    nested.__aexit__ = AsyncMock(return_value=False)
    db.begin_nested = MagicMock(return_value=nested)

    fake_redis = AsyncMock()
    fake_redis.set = AsyncMock(return_value=True)
    fake_redis.publish = AsyncMock(return_value=1)

    async def _fake_redis_client() -> AsyncMock:
        return fake_redis

    with (
        patch("app.core.redis.redis_client", new=_fake_redis_client),
        patch("app.services.mobile_push.queue_push"),
    ):
        await _report_unquarantined_auth_failure(
            db,
            assignment=assignment,
            agent=agent,
            run_id="run-fanout-1",
            reason="built-in assignment",
            recipient_id=run_user,
        )

    db.add.assert_called_once()
    stored = db.add.call_args[0][0]
    assert stored.user_id == run_user
    assert stored.activity_type == "assignment_auth_failure"
    # The notice is the run user's alone: never the company channel.
    assert [c.args[0] for c in fake_redis.publish.call_args_list] == [f"activity:{run_user}"]
