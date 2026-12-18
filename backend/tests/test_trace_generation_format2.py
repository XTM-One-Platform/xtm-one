"""The trace layer stores model-call inputs as format 2 (#1535).

Each loop call keeps only what changed since the previous one; Langfuse still
receives what it did before; every trace is readable on its own.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any
from unittest.mock import MagicMock, patch

from app.services import langfuse_tracing as lft
from app.services.tracing import prompt_chain as pc

SYSTEM = {"role": "system", "content": "You are the analyst."}


def _root() -> dict[str, Any]:
    return {
        "trace": None,
        "generation": None,
        "client": None,
        "parent_ctx": None,
        "metadata": {},
        "local_input": {"agent": "A"},
        "local_spans": [],
        "local_trace_id": uuid.uuid4(),
        "local_source": "agent-chat",
        "local_name": "agent-chat:a",
        "local_started_at": datetime.now(UTC),
        "local_metadata": {},
        "local_tags": [],
    }


def _close(gen: dict | None) -> None:
    lft.end_generation(gen, output="ok", usage={"input_tokens": 1, "output_tokens": 1}, model="m")


def _flush(root: dict) -> tuple[Any, list]:
    with patch("app.services.tracing.dispatcher.submit_trace_for_flush") as submit:
        lft.end_trace(root, output="done", usage={"input_tokens": 1, "output_tokens": 1}, model="m")
    trace, spans = submit.call_args.args
    return trace, spans


async def _rebuild(trace, spans, span) -> dict:
    inputs = {str(s.id): s.input for s in spans}
    return await pc.rebuild_input(trace.input, inputs, str(span.id))


def _loop(root: dict, prompts: list[list[dict]], tools=None) -> None:
    iteration = lft.start_iteration_span(iteration=1, parent_ctx=root)
    for prompt in prompts:
        _close(lft.start_llm_generation(iteration, model="m", messages=prompt, tools=tools))
    lft.end_span(iteration, output="done")


async def test_loop_calls_are_chained_and_rebuild_to_each_prompt():
    root = _root()
    prompts = [
        [SYSTEM, {"role": "user", "content": "q1"}],
        [
            SYSTEM,
            {"role": "user", "content": "q1"},
            {"role": "assistant", "content": "a1"},
            {"role": "user", "content": "q2"},
        ],
        [
            SYSTEM,
            {"role": "user", "content": "q1"},
            {"role": "assistant", "content": "a1"},
            {"role": "user", "content": "q2"},
            {"role": "assistant", "content": "a2"},
        ],
    ]
    _loop(root, prompts)
    trace, spans = _flush(root)
    calls = [s for s in spans if s.name == "llm_call"]

    assert trace.input["agent"] == "A"
    assert pc.REGISTRY_KEY in trace.input
    assert all(s.input["format"] == pc.FORMAT for s in calls)
    assert "prior_message_count" not in calls[0].input
    assert calls[1].input["base_span_id"] == str(calls[0].id)
    assert calls[2].input["prior_message_count"] == 4
    for span, prompt in zip(calls, prompts, strict=True):
        assert (await _rebuild(trace, spans, span))["messages"] == prompt


def test_langfuse_still_gets_the_full_prompt():
    root = _root()
    parent_span = MagicMock()
    iteration = {**lft.start_iteration_span(iteration=1, parent_ctx=root), "trace": parent_span}
    prompt = [SYSTEM, {"role": "user", "content": "q1"}]
    lft.start_llm_generation(iteration, model="m", messages=prompt)
    lft.start_llm_generation(iteration, model="m", messages=[*prompt, {"role": "assistant", "content": "a"}])

    sent = parent_span.start_observation.call_args.kwargs["input"]
    assert [m["content"] for m in sent["messages"]] == ["You are the analyst.", "q1", "a"]
    assert "prior_message_count" not in sent


async def test_empty_retry_after_compaction_rebuilds_to_the_compacted_prompt():
    """The retry's durable input is the list actually sent, not a count taken before compaction."""
    root = _root()
    iteration = lft.start_iteration_span(iteration=1, parent_ctx=root)
    long = [SYSTEM, *({"role": "user", "content": f"m{i}"} for i in range(6))]
    _close(lft.start_llm_generation(iteration, model="m", messages=long))
    compacted = [SYSTEM, {"role": "user", "content": "summary"}, {"role": "system", "content": "please respond"}]
    _close(
        lft.start_empty_response_retry_generation(
            iteration,
            model="m",
            delta_messages=[{"role": "system", "content": "please respond"}],
            prior_message_count=len(long),
            messages=compacted,
        )
    )
    lft.end_span(iteration, output="done")
    trace, spans = _flush(root)
    retry = next(s for s in spans if s.name == "attempt:empty_response_retry")

    assert (await _rebuild(trace, spans, retry))["messages"] == compacted


async def test_continuation_joins_the_chain_and_keeps_its_attempt():
    root = _root()
    iteration = lft.start_iteration_span(iteration=1, parent_ctx=root)
    prompt = [SYSTEM, {"role": "user", "content": "q"}]
    _close(lft.start_llm_generation(iteration, model="m", messages=prompt))
    sent = [*prompt, {"role": "assistant", "content": "part"}, {"role": "user", "content": "continue"}]
    _close(lft.start_continuation_generation(iteration, n=1, model="m", messages=sent))
    lft.end_span(iteration, output="done")
    trace, spans = _flush(root)
    cont = next(s for s in spans if s.name == "attempt:continuation:1")

    assert cont.input["prior_message_count"] == 2
    assert cont.input["continuation_attempt"] == 1
    assert (await _rebuild(trace, spans, cont))["messages"] == sent


async def test_one_shot_generation_is_not_chained_but_uses_refs():
    root = _root()
    _close(lft.start_direct_generation(root, model="m", messages=[{"role": "user", "content": "x"}], system_prompt="S"))
    trace, spans = _flush(root)
    (span,) = spans

    assert "prior_message_count" not in span.input
    assert "system_prompt" not in span.input
    assert (await _rebuild(trace, spans, span))["system_prompt"] == "S"


async def test_a_resumed_turn_starts_its_own_chain():
    """FR-003a: a resume after a redeploy opens a new trace whose first call is complete."""
    cut = _root()
    prompt = [SYSTEM, {"role": "user", "content": "q"}]
    _loop(cut, [prompt, [*prompt, {"role": "assistant", "content": "a"}]])
    _flush(cut)

    resumed = _root()
    _loop(resumed, [[*prompt, {"role": "assistant", "content": "a"}, {"role": "user", "content": "resume"}]])
    trace, spans = _flush(resumed)
    (call,) = [s for s in spans if s.name == "llm_call"]

    assert "prior_message_count" not in call.input
    assert set(trace.input[pc.REGISTRY_KEY]) >= {call.input["messages"][0]["content_ref"]}
    rebuilt = await _rebuild(trace, spans, call)
    assert rebuilt["earlier_context_unavailable"] is False
