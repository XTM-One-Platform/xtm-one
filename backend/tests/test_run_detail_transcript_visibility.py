"""Run detail transcript visibility (#3494, #3495).

A company-managed run is visible to every user but executes as its run-as
user, who may be an administrator: its tool calls and tool results are
returned whole only to an admin or to the run's own user. Any other viewer
gets the step names, the final response and the summary, without the
arguments and results.
"""

from __future__ import annotations

import datetime
import uuid
from types import SimpleNamespace

import pytest

from app.api.v1.helpers import redact_run_steps, run_transcript_readable


class _Result:
    def __init__(self, *, scalar=None, count=None, rows=None):
        self._scalar = scalar
        self._count = count
        self._rows = rows or []

    def scalar_one_or_none(self):
        return self._scalar

    def scalar_one(self):
        return self._count

    def scalars(self):
        return SimpleNamespace(all=lambda: self._rows)


class _DB:
    """Pop-style session in ``get_run_detail``'s query order."""

    def __init__(self, results):
        self._queue = list(results)

    async def execute(self, _statement, *_args, **_kwargs):
        return self._queue.pop(0) if self._queue else _Result()


def _run(*, user_id, is_company_managed):
    return SimpleNamespace(
        id=uuid.uuid4(),
        assignment_id=uuid.uuid4(),
        agent_id=uuid.uuid4(),
        user_id=user_id,
        is_company_managed=is_company_managed,
        status="completed",
        messages=[dict(m) for m in _MESSAGES],
        notification_sent=False,
        parent_run_id=None,
        trigger_payload=None,
        trigger_context=None,
        actions_taken=None,
        result_summary="the summary",
        error=None,
        interrupted=False,
        pending_approvals=None,
        approval_decisions=None,
        failure_cause=None,
        failure_determination=None,
        stop_reason=None,
        result_delivered=False,
        human_input_question=None,
        human_input_response=None,
        human_input_history=None,
        langfuse_trace_id=None,
        llm_trace_id=None,
        total_input_tokens=None,
        total_output_tokens=None,
        started_at=None,
        completed_at=None,
        created_at=datetime.datetime(2026, 12, 2, tzinfo=datetime.UTC),
    )


_SECRET = "case CASE-42 owner: restricted object body"

_MESSAGES = [
    {"role": "system", "content": "persona"},
    {"role": "user", "content": "the rendered prompt"},
    {
        "role": "assistant",
        "content": "reading the case",
        "tool_calls": [{"id": "call-1", "name": "get_case", "arguments": {"case_id": "CASE-42"}}],
    },
    {"role": "tool", "name": "get_case", "tool_call_id": "call-1", "content": _SECRET},
    {"role": "assistant", "content": "final answer"},
]


async def _detail(*, run_user_id, is_company_managed, viewer_id, is_admin):
    from app.api.v1 import assignments as assignments_api

    run = _run(user_id=run_user_id, is_company_managed=is_company_managed)
    agent = SimpleNamespace(name="Agent", icon="Bot")
    assignment = SimpleNamespace(name="Assignment", notify_on_complete=False, show_in_digest=False)
    results = [_Result(scalar=run), _Result(scalar=agent), _Result(scalar=assignment), _Result(count=0)]
    if is_admin or (not is_company_managed and run_user_id == viewer_id):
        results.append(_Result(rows=[]))
    db = _DB(results)
    user = SimpleNamespace(id=viewer_id, is_admin=is_admin)
    return await assignments_api.get_run_detail(str(run.id), user=user, db=db)


def _flat(resp) -> str:
    return repr(resp.agentic_steps)


@pytest.mark.asyncio
async def test_a_non_admin_stranger_gets_no_tool_result_of_a_company_managed_run():
    run_as = uuid.uuid4()
    resp = await _detail(run_user_id=run_as, is_company_managed=True, viewer_id=uuid.uuid4(), is_admin=False)
    steps = resp.agentic_steps
    assert steps is not None
    assert _SECRET not in _flat(resp)
    assert "CASE-42" not in _flat(resp)
    assert not [s for s in steps if s["type"] == "tool_result"]
    calls = [s for s in steps if s["type"] == "tool_calls"]
    assert calls == [
        {
            "type": "tool_calls",
            "content": "",
            "tool_calls": [{"id": "call-1", "name": "get_case", "arguments": {}}],
            "redacted": True,
        }
    ]
    # The final response and the summary stay visible.
    assert steps[-1] == {"type": "response", "content": "final answer"}
    assert resp.result_summary == "the summary"
    # The rendered prompt carries the trigger data: hidden too.
    assert resp.rendered_prompt is None


@pytest.mark.asyncio
async def test_an_admin_keeps_the_full_transcript_of_a_company_managed_run():
    resp = await _detail(run_user_id=uuid.uuid4(), is_company_managed=True, viewer_id=uuid.uuid4(), is_admin=True)
    assert _SECRET in _flat(resp)
    assert "CASE-42" in _flat(resp)
    assert resp.rendered_prompt == "the rendered prompt"


@pytest.mark.asyncio
async def test_the_run_as_user_keeps_the_full_transcript_of_a_company_managed_run():
    run_as = uuid.uuid4()
    resp = await _detail(run_user_id=run_as, is_company_managed=True, viewer_id=run_as, is_admin=False)
    assert _SECRET in _flat(resp)
    assert resp.rendered_prompt == "the rendered prompt"


@pytest.mark.asyncio
async def test_a_personal_run_is_unchanged_for_its_owner():
    owner = uuid.uuid4()
    resp = await _detail(run_user_id=owner, is_company_managed=False, viewer_id=owner, is_admin=False)
    assert _SECRET in _flat(resp)
    assert [s["type"] for s in resp.agentic_steps] == ["tool_calls", "tool_result", "response"]


def test_run_transcript_readable_rule():
    run_as = uuid.uuid4()
    run = SimpleNamespace(user_id=run_as, is_company_managed=True)
    assert run_transcript_readable(run, uuid.uuid4(), is_admin=True)
    assert run_transcript_readable(run, run_as, is_admin=False)
    assert not run_transcript_readable(run, uuid.uuid4(), is_admin=False)
    personal = SimpleNamespace(user_id=run_as, is_company_managed=False)
    assert run_transcript_readable(personal, run_as, is_admin=False)
    orphan = SimpleNamespace(user_id=None, is_company_managed=True)
    assert not run_transcript_readable(orphan, uuid.uuid4(), is_admin=False)


def test_redact_run_steps_keeps_names_and_the_final_response():
    steps = [
        {"type": "tool_calls", "content": "thinking", "tool_calls": [{"id": "a", "name": "t", "arguments": {"x": 1}}]},
        {"type": "tool_result", "name": "t", "tool_call_id": "a", "content": "secret"},
        {"type": "response", "content": "done"},
    ]
    assert redact_run_steps(steps) == [
        {
            "type": "tool_calls",
            "content": "",
            "tool_calls": [{"id": "a", "name": "t", "arguments": {}}],
            "redacted": True,
        },
        {"type": "response", "content": "done"},
    ]


def test_in_run_search_skips_the_conversation_log_without_transcript_access():
    from app.services.builtin_tools.agent_builder import _search_run_content

    run = SimpleNamespace(
        id=uuid.uuid4(),
        result_summary="summary",
        error=None,
        human_input_question=None,
        human_input_response=None,
        human_input_history=None,
        trigger_payload=None,
        trigger_context=None,
        actions_taken=None,
        messages=[dict(m) for m in _MESSAGES],
    )
    shown = _search_run_content(run, "restricted object")
    assert "Found 1 match(es)" in shown
    assert "object body" in shown
    hidden = _search_run_content(run, "restricted object", include_messages=False)
    assert hidden.startswith("No matches")
    assert "object body" not in hidden
    assert "not the conversation log" in hidden
