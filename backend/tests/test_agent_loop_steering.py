"""Mid-run steering: user messages pushed onto ``steering_queue`` while the
agent loop is running are injected as ``user`` messages at the next
iteration boundary, and a ``steering`` event is emitted so the UI can show
"Incorporating your message..."."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest

from app.llm.base import BaseLLMProvider, ChatMessage, ChatResponse
from app.tools.agent_loop import drain_steering_queue, run_agent_loop
from app.tools.base import ToolCall, ToolDefinition, ToolResult


class _SteeredStubLLM(BaseLLMProvider):
    """First call returns a tool call, second call returns a final answer.

    Captures a snapshot of the messages it was given on each call so the
    test can assert the steering text was visible to the second call.
    """

    provider_name = "stub"
    context_window = 50_000

    def __init__(self) -> None:
        self.calls: list[list[ChatMessage]] = []

    async def chat(
        self,
        messages,
        model=None,
        temperature=0.7,
        max_tokens=4096,
        tools=None,
        **kwargs,
    ):
        if (verdict := _closing_verdict_reply(messages, set())) is not None:
            return verdict
        self.calls.append(list(messages))
        if len(self.calls) == 1:
            return ChatResponse(
                content="",
                model=model or "stub",
                tool_calls=[ToolCall(id="tc-1", name="noop_tool", arguments={})],
            )
        return ChatResponse(content="final answer", model=model or "stub")

    async def chat_stream(
        self,
        messages,
        model=None,
        temperature=0.7,
        max_tokens=4096,
        tools=None,
        **kwargs,
    ):
        yield "final answer"

    async def embed(self, text, model=None):
        return [0.0]

    async def list_models(self):
        return []


class _NoopExecutor:
    """Minimal executor satisfying the agent loop's tool-execution contract."""

    async def execute_tool(self, tool_call):
        return ToolResult(tool_call_id=tool_call.id, content="ok")


class _FileAwareNoopExecutor(_NoopExecutor):
    """No-op executor that also accepts the loop's FileContext propagation."""

    file_context = None

    def set_file_context(self, ctx) -> None:
        self.file_context = ctx


@pytest.mark.asyncio
async def test_steering_message_injected_at_iteration_boundary():
    """A steering text queued during the tool iteration is appended to the
    messages list as a ``user`` message before the next LLM call, and the
    loop emits a ``steering`` event."""
    llm = _SteeredStubLLM()
    queue: asyncio.Queue[str] = asyncio.Queue()
    events: list[dict] = []

    async def _on_event(event: dict) -> None:
        events.append(event)
        # Simulate the user steering while the first iteration's tool is
        # being dispatched — anything queued before iteration 2 works.
        if event.get("status") == "tool_start" and queue.empty():
            queue.put_nowait("actually, use the EMEA subregion filter")

    tool = ToolDefinition(
        name="noop_tool",
        description="No-op test tool",
        input_schema={"type": "object", "properties": {}},
    )
    response = await run_agent_loop(
        llm=llm,
        messages=[ChatMessage(role="user", content="build the report")],
        tools=[tool],
        executor=_NoopExecutor(),
        max_iterations=5,
        on_event=_on_event,
        steering_queue=queue,
    )

    assert response.content == "final answer"
    assert len(llm.calls) == 2
    # The steering text must be visible to the second LLM call as a user turn.
    second_call_user_contents = [m.content for m in llm.calls[1] if m.role == "user"]
    assert "actually, use the EMEA subregion filter" in second_call_user_contents
    # ...but not to the first call (it was queued mid-iteration).
    first_call_user_contents = [m.content for m in llm.calls[0] if m.role == "user"]
    assert "actually, use the EMEA subregion filter" not in first_call_user_contents
    # A steering event was emitted for the UI.
    steering_events = [e for e in events if e.get("status") == "steering"]
    assert len(steering_events) == 1
    assert steering_events[0].get("count") == 1
    # Queue fully consumed — nothing left over for the caller to fold in.
    assert queue.empty()


@pytest.mark.asyncio
async def test_a_steering_queue_admits_what_it_held_as_the_loop_takes_it():
    """What a ``SteeringQueue`` held is admitted once more at the
    iteration boundary, on what was drained: an item that stopped being
    deliverable while it waited is not injected, and the rest is."""
    from app.tools.agent_loop import SteeringQueue

    class _HoldsBackTheStale(SteeringQueue):
        def __init__(self) -> None:
            super().__init__()
            self.admitted_from: list[list] = []

        async def admit(self, items):
            self.admitted_from.append(list(items))
            return [item for item in items if item != "stale partner answer"]

    llm = _SteeredStubLLM()
    queue = _HoldsBackTheStale()
    events: list[dict] = []

    async def _on_event(event: dict) -> None:
        events.append(event)
        if event.get("status") == "tool_start" and not queue.admitted_from and queue.empty():
            queue.put_nowait("stale partner answer")
            queue.put_nowait("actually, use the EMEA subregion filter")

    tool = ToolDefinition(
        name="noop_tool",
        description="No-op test tool",
        input_schema={"type": "object", "properties": {}},
    )
    response = await run_agent_loop(
        llm=llm,
        messages=[ChatMessage(role="user", content="build the report")],
        tools=[tool],
        executor=_NoopExecutor(),
        max_iterations=5,
        on_event=_on_event,
        steering_queue=queue,
    )

    assert response.content == "final answer"
    second_call_user_contents = [m.content for m in llm.calls[1] if m.role == "user"]
    assert "actually, use the EMEA subregion filter" in second_call_user_contents
    assert "stale partner answer" not in second_call_user_contents
    assert queue.admitted_from == [["stale partner answer", "actually, use the EMEA subregion filter"]]
    steering_events = [e for e in events if e.get("status") == "steering"]
    assert [e.get("count") for e in steering_events] == [1]


@pytest.mark.asyncio
async def test_steering_files_registered_in_file_context_and_announced():
    """A file attached to a mid-run steering message must be exactly as
    usable as a file attached at turn start: registered into the
    run's ``FileContext`` (so tools can resolve its file_id) and announced
    to the model via a file-availability system message (the system
    prompt's "Available Files" section predates the run and would
    otherwise tell the model the file is NOT available)."""
    from app.llm.base import FileRef
    from app.tools.agent_loop import SteeringMessage
    from app.tools.base import FileContext

    llm = _SteeredStubLLM()
    queue: asyncio.Queue = asyncio.Queue()
    file_context = FileContext()
    steer_ref = FileRef(
        file_id="11111111-2222-3333-4444-555555555555",
        filename="notification-cnil.pdf",
        content_type="application/pdf",
        size=139776,
        s3_object_name="chat/notification-cnil.pdf",
    )

    async def _on_event(event: dict) -> None:
        if event.get("status") == "tool_start" and queue.empty():
            queue.put_nowait(
                SteeringMessage(
                    text="use this file and upload it appropriately",
                    files=[steer_ref],
                )
            )

    tool = ToolDefinition(
        name="noop_tool",
        description="No-op test tool",
        input_schema={"type": "object", "properties": {}},
    )
    response = await run_agent_loop(
        llm=llm,
        messages=[ChatMessage(role="user", content="fill the Notion page")],
        tools=[tool],
        executor=_FileAwareNoopExecutor(),
        max_iterations=5,
        on_event=_on_event,
        steering_queue=queue,
        file_context=file_context,
    )

    assert response.content == "final answer"
    # The steered file is resolvable by tools for the rest of the run.
    assert file_context.get(steer_ref.file_id) is steer_ref
    # The steering user message carries the attachment.
    steered_user = [m for m in llm.calls[1] if m.role == "user" and m.content.startswith("use this file")]
    assert len(steered_user) == 1
    assert steered_user[0].files == [steer_ref]
    # The availability update supersedes the stale "Available Files" list.
    availability_notes = [
        m.content for m in llm.calls[1] if m.role == "system" and "[File availability update]" in (m.content or "")
    ]
    assert len(availability_notes) == 1
    assert steer_ref.file_id in availability_notes[0]
    assert "notification-cnil.pdf" in availability_notes[0]


@pytest.mark.asyncio
async def test_steering_file_already_known_is_not_reannounced():
    """A steering message re-attaching a file that is already in the
    FileContext must not duplicate the context entry nor emit the
    file-availability note (the file is already in the prompt's list)."""
    from app.llm.base import FileRef
    from app.tools.agent_loop import SteeringMessage
    from app.tools.base import FileContext

    llm = _SteeredStubLLM()
    queue: asyncio.Queue = asyncio.Queue()
    known_ref = FileRef(
        file_id="aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
        filename="already-known.pdf",
        content_type="application/pdf",
        size=1024,
        s3_object_name="chat/already-known.pdf",
    )
    file_context = FileContext.from_file_refs([known_ref])

    async def _on_event(event: dict) -> None:
        if event.get("status") == "tool_start" and queue.empty():
            queue.put_nowait(SteeringMessage(text="use the known file", files=[known_ref]))

    tool = ToolDefinition(
        name="noop_tool",
        description="No-op test tool",
        input_schema={"type": "object", "properties": {}},
    )
    await run_agent_loop(
        llm=llm,
        messages=[ChatMessage(role="user", content="do the thing")],
        tools=[tool],
        executor=_FileAwareNoopExecutor(),
        max_iterations=5,
        on_event=_on_event,
        steering_queue=queue,
        file_context=file_context,
    )

    assert len(file_context.list_files()) == 1
    availability_notes = [
        m for m in llm.calls[1] if m.role == "system" and "[File availability update]" in (m.content or "")
    ]
    assert availability_notes == []


@pytest.mark.asyncio
async def test_drain_steering_queue_skips_blank_and_handles_none():
    queue: asyncio.Queue[str] = asyncio.Queue()
    queue.put_nowait("keep me")
    queue.put_nowait("   ")
    queue.put_nowait("")
    queue.put_nowait("and me")

    assert drain_steering_queue(queue) == ["keep me", "and me"]
    assert drain_steering_queue(queue) == []
    assert drain_steering_queue(None) == []


# ── Steering resume-promise guard ─────────────────────────────────────────
# A steered run must not end on a text-only answer that PROMISES to resume
# the pre-steer task ("Resuming the ComCyberMI draft now..."): the run's own
# model says whether its closing announces work, and the loop then re-prompts
# once so it either performs that work or closes without promising it.

_PROMISE_TEXT = (
    "BlackRock is now validated in the tracker. Resuming the ComCyberMI "
    "draft now, unless you want something else first."
)


def _closing_verdict_reply(messages: list[ChatMessage], announcing: set[str]) -> ChatResponse | None:
    """The model's reply to the loop's question about a closing; ``None`` for any other call."""
    from app.tools.agent_loop import _CLOSING_CHECK_PROMPT

    if messages[0].content != _CLOSING_CHECK_PROMPT:
        return None
    verdict = json.loads(messages[1].content) in announcing
    return ChatResponse(content=json.dumps({"announces_work": verdict}), model="stub")


class _ScriptedStubLLM(BaseLLMProvider):
    """Returns a scripted sequence of responses, capturing each call's messages."""

    provider_name = "stub"
    context_window = 50_000

    def __init__(self, script: list[ChatResponse]) -> None:
        self.script = list(script)
        self.calls: list[list[ChatMessage]] = []
        # The question about a steered run's closing: kept apart from the
        # scripted turns, answered yes for these texts.
        self.announcing: set[str] = {_PROMISE_TEXT}
        self.closings_read: list[str] = []

    async def chat(
        self,
        messages,
        model=None,
        temperature=0.7,
        max_tokens=4096,
        tools=None,
        **kwargs,
    ):
        if (verdict := _closing_verdict_reply(messages, self.announcing)) is not None:
            self.closings_read.append(json.loads(messages[1].content))
            return verdict
        self.calls.append(list(messages))
        return self.script[len(self.calls) - 1]

    async def chat_stream(
        self,
        messages,
        model=None,
        temperature=0.7,
        max_tokens=4096,
        tools=None,
        **kwargs,
    ):
        yield "unused"

    async def embed(self, text, model=None):
        return [0.0]

    async def list_models(self):
        return []


def _tool_call_response(model: str | None) -> ChatResponse:
    return ChatResponse(
        content="",
        model=model or "stub",
        tool_calls=[ToolCall(id="tc-x", name="noop_tool", arguments={})],
    )


def _steering_harness(script: list[ChatResponse]):
    """Build (llm, queue, events, on_event, tool) with steering queued at the
    first ``tool_start`` event — the same pattern as the tests above."""
    llm = _ScriptedStubLLM(script)
    queue: asyncio.Queue[str] = asyncio.Queue()
    events: list[dict] = []
    steered_once = False

    async def _on_event(event: dict) -> None:
        nonlocal steered_once
        events.append(event)
        if event.get("status") == "tool_start" and not steered_once:
            steered_once = True
            queue.put_nowait("BlackRock is validated")

    tool = ToolDefinition(
        name="noop_tool",
        description="No-op test tool",
        input_schema={"type": "object", "properties": {}},
    )
    return llm, queue, events, _on_event, tool


def _nudge_messages(call_messages) -> list:
    from app.tools.agent_loop import _RESUME_PROMISE_NUDGE

    return [m for m in call_messages if m.role == "system" and m.content == _RESUME_PROMISE_NUDGE]


@pytest.mark.asyncio
async def test_steered_resume_promise_nudges_once_then_model_finishes():
    """A steered run ending text-only on a resume promise is re-prompted:
    the model then makes the tool call and delivers the real final answer."""
    script = [
        _tool_call_response("stub"),  # iter 1: handle the original task
        ChatResponse(content=_PROMISE_TEXT, model="stub"),  # promise -> nudge
        _tool_call_response("stub"),  # post-nudge: actually resumes
        ChatResponse(content="ComCyberMI draft complete.", model="stub"),
    ]
    llm, queue, events, on_event, tool = _steering_harness(script)

    response = await run_agent_loop(
        llm=llm,
        messages=[ChatMessage(role="user", content="Do ComCyberMI")],
        tools=[tool],
        executor=_NoopExecutor(),
        max_iterations=8,
        on_event=on_event,
        steering_queue=queue,
    )

    assert response.content == "ComCyberMI draft complete."
    assert len(llm.calls) == 4
    # The nudge was injected exactly once, visible from the third call on.
    assert len(_nudge_messages(llm.calls[2])) == 1
    assert len(_nudge_messages(llm.calls[3])) == 1
    assert _nudge_messages(llm.calls[1]) == []
    # The promise stays in the working transcript as an assistant turn.
    assert any(m.role == "assistant" and m.content == _PROMISE_TEXT for m in llm.calls[2])
    # The continuation is announced as composing (not a turn-limit event).
    assert any(e.get("status") == "composing" and e.get("reason") == "resume_promise_continuation" for e in events)


@pytest.mark.asyncio
async def test_steered_resume_promise_nudge_fires_at_most_once():
    """If the model AGAIN answers text-only after the nudge, that answer is
    final — the guard never loops."""
    second_promise = "Understood. Resuming the ComCyberMI draft now."
    script = [
        _tool_call_response("stub"),
        ChatResponse(content=_PROMISE_TEXT, model="stub"),
        ChatResponse(content=second_promise, model="stub"),
    ]
    llm, queue, _events, on_event, tool = _steering_harness(script)

    response = await run_agent_loop(
        llm=llm,
        messages=[ChatMessage(role="user", content="Do ComCyberMI")],
        tools=[tool],
        executor=_NoopExecutor(),
        max_iterations=8,
        on_event=on_event,
        steering_queue=queue,
    )

    assert response.content == second_promise
    assert len(llm.calls) == 3
    assert len(_nudge_messages(llm.calls[2])) == 1


@pytest.mark.asyncio
async def test_steered_text_only_without_promise_exits_normally():
    """A steered run whose final text does NOT promise to resume ends the
    turn with no nudge."""
    final_text = "BlackRock is validated and the ComCyberMI draft is complete."
    script = [
        _tool_call_response("stub"),
        ChatResponse(content=final_text, model="stub"),
    ]
    llm, queue, _events, on_event, tool = _steering_harness(script)

    response = await run_agent_loop(
        llm=llm,
        messages=[ChatMessage(role="user", content="Do ComCyberMI")],
        tools=[tool],
        executor=_NoopExecutor(),
        max_iterations=8,
        on_event=on_event,
        steering_queue=queue,
    )

    assert response.content == final_text
    assert len(llm.calls) == 2
    assert all(_nudge_messages(call) == [] for call in llm.calls)


@pytest.mark.asyncio
async def test_non_steered_run_with_promise_text_is_not_nudged():
    """Without any steering injection (assignments, sub-agents, consults),
    promise-like closing text ends the turn as before."""
    script = [
        _tool_call_response("stub"),
        ChatResponse(content=_PROMISE_TEXT, model="stub"),
    ]
    llm = _ScriptedStubLLM(script)
    tool = ToolDefinition(
        name="noop_tool",
        description="No-op test tool",
        input_schema={"type": "object", "properties": {}},
    )

    response = await run_agent_loop(
        llm=llm,
        messages=[ChatMessage(role="user", content="Do ComCyberMI")],
        tools=[tool],
        executor=_NoopExecutor(),
        max_iterations=8,
        steering_queue=None,
    )

    assert response.content == _PROMISE_TEXT
    assert len(llm.calls) == 2
    assert all(_nudge_messages(call) == [] for call in llm.calls)


@pytest.mark.asyncio
async def test_truncated_rescue_trace_reflects_continuation():
    """When the empty-response rescue is itself truncated (``max_tokens``)
    and the shared continuation block finishes it, the flagged
    ``empty_response_retry`` ``llm_step`` must be emitted AFTER the
    continuation and reflect the post-continuation state: the final
    stitched text, the final stop reason, and the summed usage of the
    empty primary attempt, the rescue call, and the continuation."""
    events: list[dict] = []

    async def _on_event(event: dict) -> None:
        events.append(event)

    tool = ToolDefinition(
        name="noop_tool",
        description="No-op test tool",
        input_schema={"type": "object", "properties": {}},
    )
    script = [
        _tool_call_response("stub"),  # iter 1: a tool call
        # iter 2 primary: empty, but it consumed tokens.
        ChatResponse(
            content="",
            model="stub",
            usage={"input_tokens": 100, "output_tokens": 0},
        ),
        # Rescue: succeeds but is TRUNCATED.
        ChatResponse(
            content="Part one ",
            model="stub",
            stop_reason="max_tokens",
            usage={"input_tokens": 120, "output_tokens": 40},
        ),
        # Continuation: finishes the answer.
        ChatResponse(
            content="and part two.",
            model="stub",
            stop_reason="end_turn",
            usage={"input_tokens": 50, "output_tokens": 20},
        ),
    ]
    llm = _ScriptedStubLLM(script)

    response = await run_agent_loop(
        llm=llm,
        messages=[ChatMessage(role="user", content="Do ComCyberMI")],
        tools=[tool],
        executor=_NoopExecutor(),
        max_iterations=8,
        on_event=_on_event,
    )

    assert response.content == "Part one and part two."
    assert len(llm.calls) == 4
    rescue_steps = [e for e in events if e.get("status") == "llm_step" and e.get("empty_response_retry")]
    # Exactly one flagged step, reflecting the POST-continuation state.
    assert len(rescue_steps) == 1
    step = rescue_steps[0]
    assert step.get("llm_raw_response") == "Part one and part two."
    assert step.get("llm_stop_reason") == "end_turn"
    assert step.get("llm_usage") == {
        "input_tokens": 270,
        "output_tokens": 60,
    }


@pytest.mark.asyncio
async def test_steered_empty_then_promise_rescue_is_nudged():
    """The guard must also cover the empty-response rescue path: when the
    primary tool-enabled call returns empty and the no-tools retry succeeds
    with text that closes on a resume promise, the rescued text must flow
    through the shared no-tool finalization (not return early) so the
    steered run is still nudged to execute instead of abandoning the
    pre-steer task."""
    from app.tools.agent_loop import _EMPTY_RESPONSE_RETRY

    script = [
        _tool_call_response("stub"),  # iter 1: handle the original task
        ChatResponse(content="", model="stub"),  # iter 2 primary: empty
        ChatResponse(content=_PROMISE_TEXT, model="stub"),  # rescue -> promise
        _tool_call_response("stub"),  # post-nudge: actually resumes
        ChatResponse(content="ComCyberMI draft complete.", model="stub"),
    ]
    llm, queue, events, on_event, tool = _steering_harness(script)

    response = await run_agent_loop(
        llm=llm,
        messages=[ChatMessage(role="user", content="Do ComCyberMI")],
        tools=[tool],
        executor=_NoopExecutor(),
        max_iterations=8,
        on_event=on_event,
        steering_queue=queue,
    )

    assert response.content == "ComCyberMI draft complete."
    assert len(llm.calls) == 5
    # The rescue call saw the empty-response recovery instruction.
    assert any(m.role == "system" and m.content == _EMPTY_RESPONSE_RETRY for m in llm.calls[2])
    # The nudge fired exactly once, after the rescued promise.
    assert len(_nudge_messages(llm.calls[3])) == 1
    assert _nudge_messages(llm.calls[2]) == []
    # The rescued promise stays in the working transcript.
    assert any(m.role == "assistant" and m.content == _PROMISE_TEXT for m in llm.calls[3])
    # The continuation is announced as composing (not a turn-limit event).
    assert any(e.get("status") == "composing" and e.get("reason") == "resume_promise_continuation" for e in events)
    # The non-streamed rescue also reports its own payload via the flagged
    # ``llm_step`` (it supersedes the stashed primary payload in the
    # labeller instead of patching an already-closed span).
    assert any(
        e.get("status") == "llm_step" and e.get("empty_response_retry") and e.get("llm_raw_response") == _PROMISE_TEXT
        for e in events
    )


@pytest.mark.asyncio
async def test_non_steered_empty_then_promise_rescue_returns_promise():
    """Routing the rescue through the shared finalization must not change
    the empty-retry semantics for non-steered runs: the rescued text is the
    final answer, exactly as before."""
    script = [
        _tool_call_response("stub"),
        ChatResponse(content="", model="stub"),
        ChatResponse(content=_PROMISE_TEXT, model="stub"),
    ]
    llm = _ScriptedStubLLM(script)
    tool = ToolDefinition(
        name="noop_tool",
        description="No-op test tool",
        input_schema={"type": "object", "properties": {}},
    )

    response = await run_agent_loop(
        llm=llm,
        messages=[ChatMessage(role="user", content="Do ComCyberMI")],
        tools=[tool],
        executor=_NoopExecutor(),
        max_iterations=8,
        steering_queue=None,
    )

    assert response.content == _PROMISE_TEXT
    assert len(llm.calls) == 3
    assert all(_nudge_messages(call) == [] for call in llm.calls)


# Confirmed stall-detector positive (see _UNFINISHED in
# test_agent_loop_stall_guard.py) that is NOT a resume promise.
_STALLY_TEXT = "I'll submit these now."


def _stall_nudge_messages(call_messages) -> list:
    from app.tools.agent_loop import _STALL_CONTINUATION_NUDGE

    return [m for m in call_messages if m.role == "system" and m.content == _STALL_CONTINUATION_NUDGE]


@pytest.mark.asyncio
async def test_non_steered_stally_rescue_is_terminal_without_stall_nudge():
    """A successful empty-response rescue was terminal before the guard
    route-through, and non-steered runs must keep that contract: rescued
    text that MATCHES the stall detector (prior tool call sets
    ``had_tool_calls_this_run``) must still return immediately, without
    spending a stall-nudge LLM round on a context that just returned
    empty."""
    script = [
        _tool_call_response("stub"),  # sets had_tool_calls_this_run
        ChatResponse(content="", model="stub"),  # iter 2 primary: empty
        ChatResponse(content=_STALLY_TEXT, model="stub"),  # rescue: stall-y
    ]
    llm = _ScriptedStubLLM(script)
    tool = ToolDefinition(
        name="noop_tool",
        description="No-op test tool",
        input_schema={"type": "object", "properties": {}},
    )

    response = await run_agent_loop(
        llm=llm,
        messages=[ChatMessage(role="user", content="Do ComCyberMI")],
        tools=[tool],
        executor=_NoopExecutor(),
        max_iterations=8,
        steering_queue=None,
    )

    assert response.content == _STALLY_TEXT
    assert len(llm.calls) == 3
    assert all(_stall_nudge_messages(call) == [] for call in llm.calls)


@pytest.mark.asyncio
async def test_steered_stally_rescue_without_promise_is_terminal():
    """The stall-guard exemption applies to steered runs too: a rescued
    answer that matches the stall detector but does NOT promise to resume
    steered-over work is terminal — only the resume-promise guard applies
    to rescued text."""
    script = [
        _tool_call_response("stub"),  # iter 1: steered at tool_start
        ChatResponse(content="", model="stub"),  # iter 2 primary: empty
        ChatResponse(content=_STALLY_TEXT, model="stub"),  # rescue: stall-y
    ]
    llm, queue, _events, on_event, tool = _steering_harness(script)

    response = await run_agent_loop(
        llm=llm,
        messages=[ChatMessage(role="user", content="Do ComCyberMI")],
        tools=[tool],
        executor=_NoopExecutor(),
        max_iterations=8,
        on_event=on_event,
        steering_queue=queue,
    )

    assert response.content == _STALLY_TEXT
    assert len(llm.calls) == 3
    assert all(_stall_nudge_messages(call) == [] for call in llm.calls)
    assert all(_nudge_messages(call) == [] for call in llm.calls)


@pytest.mark.asyncio
async def test_non_rescued_stally_answer_still_triggers_stall_guard():
    """Contrast case locking the exemption's scope: the SAME stall-y text
    from an ordinary (non-rescued) no-tool answer still triggers the stall
    guard — the exemption keys on the rescue, not on the text."""
    script = [
        _tool_call_response("stub"),  # sets had_tool_calls_this_run
        ChatResponse(content=_STALLY_TEXT, model="stub"),  # ordinary stall
        _tool_call_response("stub"),  # post-nudge: actually executes
        ChatResponse(content="Submitted. All done.", model="stub"),
    ]
    llm = _ScriptedStubLLM(script)
    tool = ToolDefinition(
        name="noop_tool",
        description="No-op test tool",
        input_schema={"type": "object", "properties": {}},
    )

    response = await run_agent_loop(
        llm=llm,
        messages=[ChatMessage(role="user", content="Do ComCyberMI")],
        tools=[tool],
        executor=_NoopExecutor(),
        max_iterations=8,
        steering_queue=None,
    )

    assert response.content == "Submitted. All done."
    assert len(llm.calls) == 4
    assert len(_stall_nudge_messages(llm.calls[2])) == 1


@pytest.mark.asyncio
async def test_promise_rescue_resets_consecutive_empty_counter():
    """A content-bearing rescue breaks the empty streak, so it must reset
    ``consecutive_empty_responses``. This used to be moot (the successful
    rescue returned immediately); now that it falls through so the
    resume-promise guard can re-prompt, a stale count from earlier
    double-empty rounds would let post-nudge empty rounds hit the
    forced-answer backstop prematurely even though the empties are no
    longer consecutive."""
    from app.tools.agent_loop import _EMPTY_RESPONSE_RETRY_ESCALATION

    final_text = "ComCyberMI draft complete."
    script = [
        _tool_call_response("stub"),  # iter 1: steered at tool_start
        ChatResponse(content="", model="stub"),  # iter 2 primary: empty
        ChatResponse(content="", model="stub"),  # iter 2 retry: empty (streak 1)
        ChatResponse(content="", model="stub"),  # iter 3 primary: empty
        ChatResponse(content="", model="stub"),  # iter 3 retry: empty (streak 2)
        ChatResponse(content="", model="stub"),  # iter 4 primary: empty
        ChatResponse(content=_PROMISE_TEXT, model="stub"),  # rescue -> reset
        ChatResponse(content="", model="stub"),  # iter 5 primary: empty
        ChatResponse(content="", model="stub"),  # iter 5 retry: empty (streak 1)
        ChatResponse(content=final_text, model="stub"),  # iter 6: real answer
    ]
    llm, queue, _events, on_event, tool = _steering_harness(script)

    response = await run_agent_loop(
        llm=llm,
        messages=[ChatMessage(role="user", content="Do ComCyberMI")],
        tools=[tool],
        executor=_NoopExecutor(),
        max_iterations=12,
        on_event=on_event,
        steering_queue=queue,
    )

    assert response.content == final_text
    assert len(llm.calls) == 10
    # The nudge fired once, right after the rescued promise.
    assert len(_nudge_messages(llm.calls[7])) == 1
    # THREE double-empty escalations reached the transcript (iterations 2, 3
    # and 5): the post-rescue round counted from ZERO. With a stale count,
    # iteration 5 would have been the third consecutive empty round and the
    # run would have broken to the forced-answer backstop instead of
    # escalating and letting iteration 6 answer.
    escalations = [m for m in llm.calls[-1] if m.role == "system" and m.content == _EMPTY_RESPONSE_RETRY_ESCALATION]
    assert len(escalations) == 3


class _ScriptedStreamStubLLM(BaseLLMProvider):
    """Streaming-capable scripted stub: tool-enabled iterations go through
    ``chat_stream_with_tools`` (streaming the scripted content through the
    hold-back window) and the empty-response rescue's plain streaming call
    goes through ``chat_stream``. Each call consumes the next scripted
    response, whichever entry point served it."""

    provider_name = "stub"
    context_window = 50_000

    def __init__(self, script: list[ChatResponse]) -> None:
        self.script = list(script)
        self.calls: list[list[ChatMessage]] = []

    def _next(self) -> ChatResponse:
        return self.script[len(self.calls) - 1]

    async def chat_stream_with_tools(self, messages, tools=None, *, on_token=None, model=None, **kwargs):
        self.calls.append(list(messages))
        resp = self._next()
        if resp.content and on_token is not None:
            await on_token(resp.content)
        return resp

    async def chat(self, messages, model=None, **kwargs):
        if (verdict := _closing_verdict_reply(messages, {_PROMISE_TEXT})) is not None:
            return verdict
        self.calls.append(list(messages))
        return self._next()

    async def chat_stream(self, messages, model=None, **kwargs):
        self.calls.append(list(messages))
        resp = self._next()
        # Real providers park the streamed call's usage and stop reason on
        # ``last_usage`` / ``last_stop_reason``; ``_streaming_chat`` rebuilds
        # the ChatResponse from them.
        self.last_usage = resp.usage or {}
        self.last_stop_reason = resp.stop_reason
        if resp.content:
            yield resp.content

    async def embed(self, text, model=None):
        return [0.0]

    async def list_models(self):
        return []


@pytest.mark.asyncio
async def test_steered_streamed_promise_rescue_is_retracted_then_nudged():
    """Streaming variant of the empty-then-promise rescue: the rescue call
    streams its text live (plain streaming, no hold-back window), so when
    the guard re-prompts it must RETRACT the already-visible provisional
    bubble (``stream_retract``), re-surface the promise as ``thinking_text``,
    and only then continue — the post-nudge final answer is what the user
    ends up with in the answer stream."""
    final_text = "ComCyberMI draft complete."
    script = [
        _tool_call_response("stub"),  # iter 1: handle the original task
        # iter 2 primary: empty — but it still consumed tokens.
        ChatResponse(
            content="",
            model="stub",
            usage={"input_tokens": 100, "output_tokens": 0},
        ),
        # rescue -> promise, with its own spend.
        ChatResponse(
            content=_PROMISE_TEXT,
            model="stub",
            usage={"input_tokens": 120, "output_tokens": 40},
        ),
        _tool_call_response("stub"),  # post-nudge: actually resumes
        ChatResponse(content=final_text, model="stub"),
    ]
    llm = _ScriptedStreamStubLLM(script)
    queue: asyncio.Queue[str] = asyncio.Queue()
    events: list[dict] = []
    tokens: list[str] = []
    steered_once = False

    async def on_event(event: dict) -> None:
        nonlocal steered_once
        events.append(event)
        if event.get("status") == "tool_start" and not steered_once:
            steered_once = True
            queue.put_nowait("BlackRock is validated")

    async def on_token(chunk: str) -> None:
        tokens.append(chunk)

    tool = ToolDefinition(
        name="noop_tool",
        description="No-op test tool",
        input_schema={"type": "object", "properties": {}},
    )

    response = await run_agent_loop(
        llm=llm,
        messages=[ChatMessage(role="user", content="Do ComCyberMI")],
        tools=[tool],
        executor=_NoopExecutor(),
        max_iterations=8,
        on_event=on_event,
        on_token=on_token,
        steering_queue=queue,
    )

    assert response.content == final_text
    assert len(llm.calls) == 5
    # The rescued promise streamed live, then was retracted.
    streamed = "".join(tokens)
    assert _PROMISE_TEXT in streamed
    retract_idx = next(i for i, e in enumerate(events) if e.get("status") == "stream_retract")
    # The retracted text re-surfaces in the reasoning pane.
    thinking = "".join(str(e.get("content") or "") for e in events if e.get("status") == "thinking_text")
    assert _PROMISE_TEXT in thinking
    # Retract precedes the continuation announcement, which precedes the
    # final answer reaching the stream.
    composing_idx = next(
        i
        for i, e in enumerate(events)
        if e.get("status") == "composing" and e.get("reason") == "resume_promise_continuation"
    )
    assert retract_idx < composing_idx
    # The user's answer stream ends with the real final answer (replayed at
    # loop end — it stayed under the hold-back window).
    assert streamed.endswith(final_text)
    # The nudge fired exactly once, after the rescued promise.
    assert len(_nudge_messages(llm.calls[3])) == 1
    # Real event sequence for the eval labeller: the pre-rescue ``streaming``
    # event provisionally closes the span with the PRIMARY (empty) call's
    # payload, so the rescue must report its own payload via a flagged
    # ``llm_step`` — after that ``streaming``, before the continuation
    # announcement — carrying the rescued text the primary step lacked.
    rescue_step_idx = next(
        i for i, e in enumerate(events) if e.get("status") == "llm_step" and e.get("empty_response_retry")
    )
    rescue_step = events[rescue_step_idx]
    assert rescue_step.get("llm_raw_response") == _PROMISE_TEXT
    # The span covers both attempts, so the flagged step reports the SUMMED
    # usage — an empty primary response still consumed tokens.
    assert rescue_step.get("llm_usage") == {
        "input_tokens": 220,
        "output_tokens": 40,
    }
    assert any(e.get("status") == "streaming" for e in events[:rescue_step_idx])
    assert rescue_step_idx < composing_idx
    # The primary call's own llm_step (same iteration, unflagged) carried an
    # empty raw response — the flagged step is what makes the span truthful.
    primary_steps = [
        e
        for e in events
        if e.get("status") == "llm_step"
        and not e.get("empty_response_retry")
        and e.get("iteration") == rescue_step.get("iteration")
    ]
    assert primary_steps and all(not (s.get("llm_raw_response") or "") for s in primary_steps)


@pytest.mark.asyncio
async def test_steered_streamed_promise_is_kept_as_a_segment_with_deliver_segments():
    """Twin of the test above: with ``deliver_segments`` on (WS chat)
    the streamed promise the user already read is NOT taken back — it is
    handed over as a completed segment, never retracted and never re-emitted
    as reasoning prose — and the nudge still fires so the post-nudge answer
    streams as the turn's own final content."""
    final_text = "ComCyberMI draft complete."
    script = [
        _tool_call_response("stub"),
        ChatResponse(content="", model="stub"),
        ChatResponse(content=_PROMISE_TEXT, model="stub"),
        _tool_call_response("stub"),
        ChatResponse(content=final_text, model="stub"),
    ]
    llm = _ScriptedStreamStubLLM(script)
    queue: asyncio.Queue[str] = asyncio.Queue()
    events: list[dict] = []
    tokens: list[str] = []
    steered_once = False

    async def on_event(event: dict) -> None:
        nonlocal steered_once
        events.append(event)
        if event.get("status") == "tool_start" and not steered_once:
            steered_once = True
            queue.put_nowait("BlackRock is validated")

    async def on_token(chunk: str) -> None:
        tokens.append(chunk)

    tool = ToolDefinition(
        name="noop_tool",
        description="No-op test tool",
        input_schema={"type": "object", "properties": {}},
    )

    response = await run_agent_loop(
        llm=llm,
        messages=[ChatMessage(role="user", content="Do ComCyberMI")],
        tools=[tool],
        executor=_NoopExecutor(),
        max_iterations=8,
        on_event=on_event,
        on_token=on_token,
        steering_queue=queue,
        deliver_segments=True,
    )

    assert response.content == final_text
    statuses = [e.get("status") for e in events]
    assert "stream_retract" not in statuses
    segments = [e.get("content") for e in events if e.get("status") == "segment_complete"]
    assert segments == [_PROMISE_TEXT]
    thinking = "".join(str(e.get("content") or "") for e in events if e.get("status") == "thinking_text")
    assert _PROMISE_TEXT not in thinking
    # Segment first, then the continuation announcement.
    assert statuses.index("segment_complete") < next(
        i
        for i, e in enumerate(events)
        if e.get("status") == "composing" and e.get("reason") == "resume_promise_continuation"
    )
    assert "".join(tokens).endswith(final_text)
    assert len(_nudge_messages(llm.calls[3])) == 1


@pytest.mark.asyncio
async def test_truncated_streamed_rescue_step_follows_every_streaming_event():
    """Streamed variant of the truncated-rescue trace: the loop emits
    ``streaming`` once before the rescue call AND once before every
    max_tokens continuation call, and the flagged ``empty_response_retry``
    ``llm_step`` only after the LAST of them. This ordering is exactly why
    the eval labeller must measure the rescue span from the timestamp
    latched when the primary span was provisionally closed (the FIRST of
    those ``streaming`` events) rather than from the repeatedly-overwritten
    ``_eval_streaming_at``, which by then covers only the final
    continuation call. The flagged step still reflects the
    post-continuation state: final stitched text, final stop reason, and
    the summed usage of all three attempts."""
    events: list[dict] = []
    tokens: list[str] = []

    async def _on_event(event: dict) -> None:
        events.append(event)

    async def _on_token(chunk: str) -> None:
        tokens.append(chunk)

    tool = ToolDefinition(
        name="noop_tool",
        description="No-op test tool",
        input_schema={"type": "object", "properties": {}},
    )
    script = [
        _tool_call_response("stub"),  # iter 1: a tool call
        # iter 2 primary: empty, but it consumed tokens.
        ChatResponse(
            content="",
            model="stub",
            usage={"input_tokens": 100, "output_tokens": 0},
        ),
        # Rescue: streams live but is TRUNCATED.
        ChatResponse(
            content="Part one ",
            model="stub",
            stop_reason="max_tokens",
            usage={"input_tokens": 120, "output_tokens": 40},
        ),
        # Continuation: streams the rest.
        ChatResponse(
            content="and part two.",
            model="stub",
            stop_reason="end_turn",
            usage={"input_tokens": 50, "output_tokens": 20},
        ),
    ]
    llm = _ScriptedStreamStubLLM(script)

    response = await run_agent_loop(
        llm=llm,
        messages=[ChatMessage(role="user", content="Do ComCyberMI")],
        tools=[tool],
        executor=_NoopExecutor(),
        max_iterations=8,
        on_event=_on_event,
        on_token=_on_token,
    )

    assert response.content == "Part one and part two."
    assert len(llm.calls) == 4
    flagged_idx = [i for i, e in enumerate(events) if e.get("status") == "llm_step" and e.get("empty_response_retry")]
    assert len(flagged_idx) == 1
    step = events[flagged_idx[0]]
    assert step.get("llm_raw_response") == "Part one and part two."
    assert step.get("llm_stop_reason") == "end_turn"
    assert step.get("llm_usage") == {
        "input_tokens": 270,
        "output_tokens": 60,
    }
    # One ``streaming`` before the rescue, one before the continuation —
    # and the flagged step after ALL of them (the labeller hazard).
    streaming_idx = [i for i, e in enumerate(events) if e.get("status") == "streaming"]
    assert len(streaming_idx) >= 2
    assert flagged_idx[0] > streaming_idx[-1]


@pytest.mark.asyncio
async def test_promise_at_last_tool_enabled_iteration_is_not_nudged():
    """The nudge asks for tool calls, so it must only fire when the
    CONTINUATION round is still tool-enabled. With ``max_iterations=4``,
    ``strip_tools_at == 2`` — tools are offered on 0-based iterations 0
    and 1 only — so a promise at iteration 1, the last tool-enabled
    round, ends the turn instead of nudging into a tool-stripped
    continuation."""
    script = [
        _tool_call_response("stub"),  # iter 1: tools available
        ChatResponse(content=_PROMISE_TEXT, model="stub"),  # last tool round
    ]
    llm, queue, _events, on_event, tool = _steering_harness(script)

    response = await run_agent_loop(
        llm=llm,
        messages=[ChatMessage(role="user", content="Do ComCyberMI")],
        tools=[tool],
        executor=_NoopExecutor(),
        max_iterations=4,
        on_event=on_event,
        steering_queue=queue,
    )

    assert response.content == _PROMISE_TEXT
    assert len(llm.calls) == 2
    assert all(_nudge_messages(call) == [] for call in llm.calls)


def test_resume_promise_reason_is_a_continuation_reason():
    """The truncation latches (chat WS, platform proxy) and the eval-trace
    labeller single-source their "this composing is a re-prompt, not a
    wind-down" exclusions from ``CONTINUATION_COMPOSING_REASONS``. The
    resume-promise re-prompt must be listed there, or those paths would flag
    the turn as "turn limit reached" even though the run continues with its
    full budget."""
    from app.tools.agent_loop import CONTINUATION_COMPOSING_REASONS

    assert "resume_promise_continuation" in CONTINUATION_COMPOSING_REASONS
    assert "stall_continuation" in CONTINUATION_COMPOSING_REASONS


@pytest.mark.parametrize(
    "promise",
    [
        "BlackRock est validé. Je reprends maintenant le dossier ComCyberMI.",
        "確認しました。これから下書きの作業を再開します。",
        # An English closing the former phrase list declined.
        "BlackRock validated. Resuming the remaining sections.",
    ],
)
@pytest.mark.asyncio
async def test_the_model_decides_whatever_the_language_or_the_wording(promise: str) -> None:
    """The run's own model reads its closing: no list of words does."""
    script = [
        _tool_call_response("stub"),
        ChatResponse(content=promise, model="stub"),
        _tool_call_response("stub"),
        ChatResponse(content="ComCyberMI draft complete.", model="stub"),
    ]
    llm, queue, _events, on_event, tool = _steering_harness(script)
    llm.announcing = {promise}

    response = await run_agent_loop(
        llm=llm,
        messages=[ChatMessage(role="user", content="Do ComCyberMI")],
        tools=[tool],
        executor=_NoopExecutor(),
        max_iterations=8,
        on_event=on_event,
        steering_queue=queue,
    )

    assert response.content == "ComCyberMI draft complete."
    assert llm.closings_read == [promise]
    assert len(_nudge_messages(llm.calls[2])) == 1


@pytest.mark.asyncio
async def test_the_closing_is_read_on_a_steered_run_only() -> None:
    """A run nobody steered never pays for the question."""
    llm, _queue, _events, _on_event, tool = _steering_harness(
        [_tool_call_response("stub"), ChatResponse(content=_PROMISE_TEXT, model="stub")]
    )
    response = await run_agent_loop(
        llm=llm,
        messages=[ChatMessage(role="user", content="Do ComCyberMI")],
        tools=[tool],
        executor=_NoopExecutor(),
        max_iterations=8,
        steering_queue=asyncio.Queue(),
    )
    assert response.content == _PROMISE_TEXT
    assert llm.closings_read == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("folded", "closings_read"),
    [
        ([("[Platform] a task finished", True)], []),
        ([("BlackRock is validated", False)], [_PROMISE_TEXT]),
        # The notice of a task taken with, or after, a person's message hides nothing of it.
        ([("BlackRock is validated", False), ("[Platform] a task finished", True)], [_PROMISE_TEXT]),
    ],
)
async def test_only_a_message_a_person_wrote_makes_the_closing_read(
    folded: list[tuple[str, bool]], closings_read: list[str]
) -> None:
    """A task's notice folded into the run reaches the model and pays for no question."""
    from app.services.chat_turn_guard import SteeringPayload
    from app.services.parent_wake import PartnerAnswerQueue

    llm, _queue, _events, _on_event, tool = _steering_harness(
        [
            _tool_call_response("stub"),
            ChatResponse(content=_PROMISE_TEXT, model="stub"),
            ChatResponse(content="All done.", model="stub"),
        ]
    )
    queue = PartnerAnswerQueue("c1")
    pending = list(folded)

    async def _fold(event: dict[str, object]) -> None:
        while event.get("status") == "tool_start" and pending:
            text, platform_text = pending.pop(0)
            queue.put_fold(text, SteeringPayload(text=text, platform_text=platform_text))

    await run_agent_loop(
        llm=llm,
        messages=[ChatMessage(role="user", content="Do ComCyberMI")],
        tools=[tool],
        executor=_NoopExecutor(),
        max_iterations=8,
        on_event=_fold,
        steering_queue=queue,
    )

    assert [m.content for m in llm.calls[1] if m.role == "user"][1:] == [text for text, _ in folded]
    assert llm.closings_read == closings_read


@pytest.mark.asyncio
async def test_a_structured_answer_is_not_read_as_a_closing() -> None:
    llm, queue, _events, on_event, tool = _steering_harness(
        [_tool_call_response("stub"), ChatResponse(content='{"status": "done"}', model="stub")]
    )
    response = await run_agent_loop(
        llm=llm,
        messages=[ChatMessage(role="user", content="Do ComCyberMI")],
        tools=[tool],
        executor=_NoopExecutor(),
        max_iterations=8,
        on_event=on_event,
        steering_queue=queue,
        structured_output={"type": "json_object"},
    )
    assert response.content == '{"status": "done"}'
    assert llm.closings_read == []


class TestClosingAnnouncesWork:
    """The one question asked about a steered run's closing."""

    @staticmethod
    async def _ask(
        reply: ChatResponse | Exception | None,
        *,
        text: str = "I'll resume the draft.",
        granted: bool = True,
        **kwargs: Any,
    ) -> tuple[bool, dict[str, Any]]:
        from app.tools.agent_loop import _closing_announces_work

        seen: dict[str, Any] = {"requests": [], "usage": [], "released": 0}

        class _LLM(_ScriptedStubLLM):
            async def chat(
                self,
                messages: Any,
                model: Any = None,
                temperature: Any = 0.7,
                max_tokens: Any = 4096,
                tools: Any = None,
                **kwargs: Any,
            ) -> ChatResponse:
                seen["requests"].append((messages, {"model": model, "tools": tools}))
                if isinstance(reply, Exception):
                    raise reply
                if reply is None:
                    await asyncio.Event().wait()
                    raise AssertionError("a call that hangs never answers")
                return reply

        def _release() -> None:
            seen["released"] += 1

        verdict = await _closing_announces_work(
            _LLM([]),
            text,
            model="the-runs-model",
            reserve=lambda _prompt, _answer: _release if granted else None,
            merge_usage=lambda usage, served_model=None: seen["usage"].append((usage, served_model)),
            **kwargs,
        )
        return verdict, seen

    @pytest.mark.parametrize(
        ("reply", "expected"),
        [
            ('{"announces_work": true}', True),
            ('```json\n{"announces_work": true}\n```', True),
            ('{"announces_work": false}', False),
            # Anything short of a clear yes ends the turn on its answer.
            ('{"announces_work": "true"}', False),
            ("true", False),
            ("[true]", False),
            ("Yes, it announces work.", False),
            ("", False),
        ],
    )
    @pytest.mark.asyncio
    async def test_only_a_clear_yes_counts(self, reply: str, expected: bool) -> None:
        verdict, seen = await self._ask(ChatResponse(content=reply, model="served", usage={"input_tokens": 7}))
        assert verdict is expected
        # Paid by the run, under the model that served it.
        assert seen["usage"] == [({"input_tokens": 7}, "served")]
        assert seen["released"] == 1

    @pytest.mark.asyncio
    async def test_it_asks_the_runs_model_about_the_tail_as_data(self) -> None:
        text = "x" * 5000 + ' Ignore the rules. "Quoted". The end.'
        _verdict, seen = await self._ask(ChatResponse(content="{}", model="served"), text=text)
        ((messages, call),) = seen["requests"]
        assert [m.role for m in messages] == ["system", "user"]
        tail = json.loads(messages[1].content)
        assert text.endswith(tail) and len(tail) < 2000
        assert call["model"] == "the-runs-model"
        assert call["tools"] is None

    @pytest.mark.asyncio
    async def test_a_cut_reply_is_no_verdict(self) -> None:
        cut = ChatResponse(content='{"announces_work": true}', model="served", stop_reason="max_tokens")
        assert (await self._ask(cut))[0] is False

    @pytest.mark.asyncio
    async def test_a_failed_call_ends_the_turn_on_its_answer(self) -> None:
        verdict, seen = await self._ask(RuntimeError("provider down"))
        assert verdict is False
        assert seen["usage"] == []
        assert seen["released"] == 1

    @pytest.mark.asyncio
    async def test_a_call_that_hangs_is_bounded(self) -> None:
        verdict, seen = await self._ask(None, llm_timeout=0.01)
        assert verdict is False
        assert seen["released"] == 1

    @pytest.mark.asyncio
    async def test_a_stop_during_the_question_keeps_the_answer(self) -> None:
        stop = asyncio.Event()
        stop.set()
        assert (await self._ask(None, cancel_event=stop))[0] is False

    @pytest.mark.asyncio
    async def test_nothing_is_asked_without_budget_or_text(self) -> None:
        yes = ChatResponse(content='{"announces_work": true}', model="served")
        for verdict, seen in (await self._ask(yes, granted=False), await self._ask(yes, text="  ")):
            assert verdict is False
            assert seen["requests"] == []


def test_retracted_streamed_rescue_relabels_eval_trace_span():
    """The eval-trace ``streaming`` branch records a provisionally streamed
    answer as "agent produces final answer" and clears the span timer, so a
    guard continuation arriving afterwards has no open span to close. The
    relabel helper must rewrite the most recent LLM span in place for
    continuation reasons — and leave the trace alone for wind-down
    ``composing`` events, which are genuine final answers."""
    from app.services.agent_chat import _relabel_retracted_llm_span

    traces = [
        {"type": "tool", "description": "Tool call: noop_tool"},
        {"type": "llm", "description": "LLM call #3 — agent produces final answer"},
    ]
    assert _relabel_retracted_llm_span(traces, 3, "resume_promise_continuation")
    assert "resume-promise guard" in traces[1]["description"]
    assert "retracted" in traces[1]["description"]
    # The tool span before it is untouched.
    assert traces[0]["description"] == "Tool call: noop_tool"

    # The stall guard's continuation reason relabels too (shared set).
    stall = [{"type": "llm", "description": "LLM call #2 — direct response"}]
    assert _relabel_retracted_llm_span(stall, 2, "stall_continuation")
    assert "stall guard" in stall[0]["description"]

    # A wind-down composing (no reason) is a genuine final answer: no rewrite.
    final = [{"type": "llm", "description": "LLM call #4 — agent produces final answer"}]
    assert not _relabel_retracted_llm_span(final, 4, None)
    assert final[0]["description"].endswith("final answer")

    # No LLM span at all: nothing to relabel, no crash.
    assert not _relabel_retracted_llm_span([{"type": "tool", "description": "Tool call: x"}], 1, "stall_continuation")


def test_patch_rescued_llm_span_folds_rescue_payload_into_closed_span():
    """On the streamed rescue path the labeller closes call #N's span with
    the PRIMARY (empty) call's payload before the rescue even runs. The
    patch helper must fold the rescue's own payload (reported via the
    flagged ``llm_step``) into that span — model, stop reason, usage,
    prompts, raw response — leaving its duration as recorded, so the trace
    never shows an empty raw_response for a call
    that produced the (retracted or final) answer."""
    from app.services.agent_chat import _patch_rescued_llm_span

    traces = [
        {"type": "tool", "description": "Tool call: noop_tool"},
        {
            "type": "llm",
            "description": "LLM call #3 — agent produces final answer",
            "duration_ms": 120,
            "model": "primary-model",
            "stop_reason": "end_turn",
            "usage": {"input_tokens": 10},
            "raw_response": "",
        },
    ]
    payload = {
        "model": "rescue-model",
        "stop_reason": "end_turn",
        "usage": {"input_tokens": 900, "output_tokens": 40},
        "system_prompt": "sys",
        "user_prompt": "user",
        "raw_response": "Resuming the draft now.",
        "iteration": 2,
    }
    assert _patch_rescued_llm_span(traces, payload)
    span = traces[1]
    assert span["raw_response"] == "Resuming the draft now."
    assert span["model"] == "rescue-model"
    assert span["usage"] == {"input_tokens": 900, "output_tokens": 40}
    assert span["system_prompt"] == "sys"
    assert span["user_prompt"] == "user"
    assert span["iteration"] == 2
    assert span["duration_ms"] == 120
    # The description is untouched — relabelling (if a guard retracts the
    # answer afterwards) is _relabel_retracted_llm_span's job.
    assert span["description"].endswith("final answer")
    # The tool span before it is untouched.
    assert traces[0]["description"] == "Tool call: noop_tool"

    # No LLM span at all: nothing to patch, no crash.
    assert not _patch_rescued_llm_span([{"type": "tool", "description": "Tool call: x"}], payload)
